"""How timers, fights and the log reader behave on lines P99 really prints."""

import os
import tempfile

os.environ.setdefault("EKCO_PARSE_STATE_DIR", tempfile.mkdtemp(prefix="ekco-test-state-"))

import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from ekco_parse.config import DEFAULT_CONFIG, Config
from ekco_parse.session import LogSession
from ekco_parse.spells import SPELL_DB, SpellDef
from ekco_parse.tailer import LogTailer

# As in the game's spells_us.txt, for a machine without the game.
SPELLS = [
    SpellDef("Invoke Fear", 7, 42.0, "mez", None, 2.5, cast_on_other="looks very afraid."),
    SpellDef("Pyrocruor", 18, 108.0, "dot", None, 4.0, cast_on_other="'s blood ignites."),
    SpellDef("Augmentation of Death", 175, 1050.0, "pet_buff", None, 6.5,
             cast_on_other="'s eyes gleam with madness."),
    SpellDef("Bond of Death Recourse", 9, 54.0, "buff", None, 0.0,
             cast_on_you="You feel your life force growing.", wear_off="The bond fades."),
]

T0 = datetime(2026, 12, 23, 16, 0, 0)


def make_session(log_dir=None, **raw) -> LogSession:
    cfg = {**DEFAULT_CONFIG, **raw}
    if log_dir:
        cfg["log_tailer"] = {**cfg["log_tailer"], "log_dir": str(log_dir)}
    session = LogSession(Config(cfg))
    session.timer_engine.audio_enabled = False
    session.timer_engine.on_learned_debuff = None
    return session


class LogCase(unittest.TestCase):
    def setUp(self):
        missing = {s.name.casefold(): s for s in SPELLS if not SPELL_DB.lookup_by_name(s.name)}
        patch = mock.patch.dict(SPELL_DB.spells_by_name, missing)
        patch.start()
        self.addCleanup(patch.stop)
        self.session = make_session()
        self.engine = self.session.timer_engine
        self.now = T0

    def say(self, message, after=0.0):
        """One log line, ``after`` seconds later, with the timers kept in step."""
        self.now += timedelta(seconds=after)
        self.engine.tick(after)
        self.session.process_line(f"[{self.now.strftime('%a %b %d %H:%M:%S %Y')}] {message}")

    def cast(self, spell, landing, after=0.0):
        self.say(f"You begin casting {spell}.", after)
        self.say(landing, round(SPELL_DB.lookup_by_name(spell).cast_time_sec))

    def rows(self, category=None):
        return sorted((t.name, t.target) for t in self.engine.active_timers.values()
                      if category in (None, t.category))


class TestFades(LogCase):
    def test_a_broken_fear_ends_its_timer(self):
        self.cast("Invoke Fear", "Lararith looks very afraid.")
        self.assertEqual(self.rows("mez"), [("Invoke Fear", "Lararith")])
        self.say("Your fear spell has worn off.", after=12)
        self.assertEqual(self.rows("mez"), [])

    def test_a_fade_ends_one_mobs_timer_the_oldest(self):
        self.cast("Dooming Darkness", "Lararith is engulfed in darkness.")
        self.cast("Dooming Darkness", "Jaelk is engulfed in darkness.", after=30)
        self.say("Your Dooming Darkness spell has worn off.", after=55)
        self.assertEqual(self.rows("snare"), [("Dooming Darkness", "Jaelk")])

    def test_a_late_fade_is_not_taken_for_another_mobs(self):
        self.cast("Pyrocruor", "Lararith's blood ignites.")
        self.cast("Pyrocruor", "Jaelk's blood ignites.", after=30)
        first = self.engine.active_timers["spell:pyrocruor::lararith"]
        self.engine.tick(first.remaining_seconds + 5.0)  # off the screen, not yet faded
        self.assertEqual(self.rows("dot"), [("Pyrocruor", "Jaelk")])
        self.say("Your Pyrocruor spell has worn off.", after=1)
        self.assertEqual(self.rows("dot"), [("Pyrocruor", "Jaelk")])

    def test_the_bond_fading_from_you_leaves_the_mobs_dot(self):
        self.cast("Bond of Death", "Lararith staggers.")
        self.say("The bond fades.", after=20)
        self.assertIn(("Bond of Death", "Lararith"), self.rows("dot"))

    def test_bond_of_death_is_one_row(self):
        self.say("You begin casting Bond of Death.")
        self.say("You feel your life force growing.", after=7)
        self.say("Lararith staggers.")
        self.assertEqual(self.rows(), [("Bond of Death", "Lararith")])


class TestUnseenDeaths(LogCase):
    """A feared mob a DoT finishes off leaves no "slain" line, only its rewards."""
    FACTION = ("Your faction standing with ClawsofVeeshan could not possibly get any worse.",
               "Your faction standing with Kromzek got better.")

    def fight(self, mob="Lararith", after=0.0):
        self.say(f"Lenann tells you, 'Attacking {mob} Master.'", after)
        self.cast("Dooming Darkness", f"{mob} is engulfed in darkness.")
        self.cast("Invoke Fear", f"{mob} looks very afraid.")
        self.cast("Pyrocruor", f"{mob}'s blood ignites.")
        self.say(f"Lenann slices {mob} for 60 points of damage.", after=1)

    def hostile(self):
        return sorted({t.target for t in self.engine.active_timers.values() if t.category != "respawn"})

    def reward(self, after=0.0, exp="You gain experience!!"):
        for line in (*self.FACTION, *([exp] if exp else [])):
            self.say(line, after)
            after = 0.0

    def test_experience_without_a_slain_line_clears_the_mobs_timers(self):
        self.fight()
        self.reward(after=9)
        self.assertEqual(self.hostile(), [])
        self.assertEqual([n for n, _ in self.rows("respawn")], ["Lararith"])
        self.assertEqual(self.session.loot_engine.mob_kills["Lararith"], 1)
        self.assertIsNone(self.session.dps_engine.active_encounter)

    def test_faction_alone_is_a_kill_too(self):
        self.fight("a hungry cube")
        self.reward(after=9, exp=None)
        self.assertEqual(self.hostile(), [])

    def test_a_named_death_is_counted_once_and_spares_the_other_mob(self):
        self.fight("Jaelk")
        self.fight("Lararith", after=5)
        self.say("You have slain Lararith!", after=5)
        self.reward()
        self.assertEqual(self.hostile(), ["Jaelk"])
        self.assertEqual(self.session.loot_engine.total_kills, 1)

    def test_the_mob_damaged_last_is_the_one_that_died(self):
        self.fight("Jaelk")
        self.fight("Lararith", after=5)
        self.say("Jaelk claws YOU for 52 points of damage.", after=2)
        self.reward(after=2)
        self.assertEqual(self.hostile(), ["Jaelk"])

    def test_with_no_pet_the_only_mob_with_a_dot_died(self):
        self.cast("Pyrocruor", "Lararith's blood ignites.")
        self.reward(after=30)
        self.assertEqual(self.hostile(), [])

    def test_a_party_kill_elsewhere_leaves_your_mob_alone(self):
        self.say("You slash Jaelk for 20 points of damage.")
        self.cast("Dooming Darkness", "Jaelk is engulfed in darkness.")
        self.say("You gain party experience!!", after=3)
        self.assertEqual(self.hostile(), ["Jaelk"])

    def test_faction_with_nobody_fought_kills_nothing(self):
        self.reward()
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.session.loot_engine.total_kills, 0)


class TestLandings(LogCase):
    def test_an_interrupted_buff_makes_no_timer(self):
        self.say("You begin casting Demi Lich.")
        self.say("Lenann slices Lararith for 61 points of damage.", after=6)
        self.say("Your spell is interrupted.", after=0)
        self.assertEqual(self.rows("buff"), [])

    def test_a_buff_cast_on_somebody_else_is_not_yours(self):
        self.say("You begin casting Spirit of Wolf.")
        self.say("Garrgamonk is surrounded by a brief lupine aura.", after=5)
        self.say("You have become better at Alteration! (200)", after=1)
        self.assertEqual(self.rows(), [])

    def test_chat_neither_starts_nor_ends_a_timer(self):
        self.cast("Demi Lich", "You feel the skin peel from your bones.")
        self.say("Garrgamonk tells the group, 'Your Demi Lich spell has worn off. lol'", after=3)
        self.say("Garrgamonk tells the group, 'You feel armored.'")
        self.assertEqual(self.rows("buff"), [("Demi Lich", "Self")])

    def test_a_trigger_can_watch_for_resists(self):
        session = make_session(triggers=[{
            "name": "Resisted", "pattern": r"^Your target resisted the (?P<spell>.+?) spell",
            "timer_seconds": 5, "alert_text": "{spell} resisted", "category": "raid"}])
        session.timer_engine.process_line("Your target resisted the Invoke Fear spell.", T0)
        self.assertEqual([t.alert_text for t in session.timer_engine.get_sorted_dots()],
                         ["Invoke Fear resisted"])


class TestPetsAndZones(LogCase):
    def buff_pet(self):
        self.cast("Augmentation of Death", "Lenann's eyes gleam with madness.")
        self.assertEqual(self.rows("pet_buff"), [("Augmentation of Death", "Lenann")])

    def test_zoning_leaves_the_pet_behind(self):
        self.buff_pet()
        self.say("You have entered Skyshrine.", after=5)
        self.assertEqual(self.rows("pet_buff"), [])

    def test_a_dismissed_pet_takes_its_buff_along(self):
        self.buff_pet()
        self.say("Kabn says, 'Sorry to have failed you, oh Great One.'", after=5)
        self.assertEqual(len(self.rows("pet_buff")), 1)  # somebody else's pet
        self.say("Lenann says, 'Sorry to have failed you, oh Great One.'")
        self.assertEqual(self.rows("pet_buff"), [])

    def test_a_dead_pet_or_player_does_not_respawn(self):
        self.say("Kebeker tells you, 'Attacking a shambling cube Master.'")
        self.say("Garrgamonk tells the guild, 'inc'")
        self.say("Kebeker has been slain by a shambling cube!", after=20)
        self.say("Garrgamonk has been slain by a shambling cube!")
        self.assertEqual(self.rows("respawn"), [])
        self.say("You have slain a shambling cube!")
        self.assertEqual([n for n, _ in self.rows("respawn")], ["a shambling cube"])

    def test_who_spelling_the_zone_differently_is_not_zoning(self):
        self.say("You have entered The Wakening Lands.")
        self.cast("Dooming Darkness", "Lararith is engulfed in darkness.")
        self.say("You have slain a wyvern!")
        self.say("There are 2 players in The Wakening Land.", after=3)
        self.assertEqual(len(self.rows("snare")), 1)
        self.assertEqual(len(self.rows("respawn")), 1)

    def test_a_no_levitation_area_is_not_a_zone(self):
        self.say("You have entered Skyshrine.")
        self.say("You have entered an area where levitation effects do not function.")
        self.assertEqual(self.session.active_zone, "Skyshrine")


class TestFights(LogCase):
    def test_what_the_mob_does_to_your_pet_is_not_your_dps(self):
        self.say("Lararith slices Lenann for 90 points of damage.")
        self.say("Lenann tells you, 'Attacking Lararith Master.'")
        self.say("Lenann slices Lararith for 60 points of damage.", after=1)
        self.say("Lararith was hit by non-melee for 340 points of damage.", after=1)
        enc = self.session.dps_engine.active_encounter
        self.assertEqual([c.name for c in enc.damage_dealers], ["Non-Melee", "Lenann"])
        self.assertEqual(enc.total_damage, 400)
        self.assertEqual(enc.target, "Lararith")

    def test_a_fallen_pet_does_not_end_the_fight(self):
        self.say("Lenann tells you, 'Attacking Lararith Master.'")
        self.say("Lenann slices Lararith for 60 points of damage.")
        self.say("Lenann has been slain by Lararith!", after=2)
        self.assertIsNotNone(self.session.dps_engine.active_encounter)
        self.say("You have slain Lararith!", after=2)
        self.assertIsNone(self.session.dps_engine.active_encounter)

    def test_a_bear_mauls(self):
        self.say("Bozer the Bear mauls Treasure Chest for 152 points of damage.")
        enc = self.session.dps_engine.active_encounter
        self.assertEqual(enc.combatants["Bozer the Bear"].damage_dealt, 152)


class TestReadingTheLog(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.log = self.dir / "eqlog_Ekco_project1999.txt"

    def append(self, text):
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(text)

    def test_a_line_caught_half_written_is_read_whole(self):
        self.append("old\n")
        tailer = LogTailer(self.log)
        self.addCleanup(tailer.close)
        tailer.open()
        self.append("[Wed Dec 23 16:00:00 2026] You have sl")
        self.assertEqual(tailer.read_available_lines(), [])
        self.append("ain Jaelk!\nnext\n")
        self.assertEqual(tailer.read_available_lines(),
                         ["[Wed Dec 23 16:00:00 2026] You have slain Jaelk!", "next"])

    def test_a_log_that_appears_later_is_read_from_its_first_line(self):
        tailer = LogTailer(self.log)
        self.addCleanup(tailer.close)
        self.assertFalse(tailer.open())
        self.append("first\nsecond\n")
        self.assertEqual(tailer.read_available_lines(), ["first", "second"])

    def test_one_bad_line_does_not_cost_the_ones_after_it(self):
        session = make_session(self.dir)
        self.append("")
        session.start(self.log)
        self.addCleanup(session.tailer.close)
        seen = []

        def process(line, update_recent=True):
            if line == "bad":
                raise RuntimeError("boom")
            seen.append(line)

        session.process_line = process
        self.append("bad\ngood\n")
        session.poll()
        self.assertEqual(seen, ["good"])

    def stamp(self, ago):
        return (datetime.now() - timedelta(seconds=ago)).strftime("[%a %b %d %H:%M:%S %Y]")

    def test_starting_up_after_standing_still_counts_the_quiet_time(self):
        self.append(f"{self.stamp(300)} You feel the skin peel from your bones.\n")
        session = make_session(self.dir)
        session.start(self.log)
        self.addCleanup(session.tailer.close)
        lich = next(t for t in session.timer_engine.active_timers.values())
        self.assertAlmostEqual(lich.remaining_seconds, lich.total_seconds - 300, delta=3)

    def test_starting_up_while_camped_keeps_buffs_frozen(self):
        self.append(f"{self.stamp(330)} You feel the skin peel from your bones.\n")
        self.append(f"{self.stamp(300)} It will take about 5 more seconds to prepare your camp.\n")
        session = make_session(self.dir)
        session.start(self.log)
        self.addCleanup(session.tailer.close)
        lich = next(t for t in session.timer_engine.active_timers.values())
        self.assertAlmostEqual(lich.remaining_seconds, lich.total_seconds - 30, delta=3)


if __name__ == "__main__":
    unittest.main()
