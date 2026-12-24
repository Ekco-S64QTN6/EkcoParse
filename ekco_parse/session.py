"""Shared log session: one place that turns EQ log lines into engine state.

Both front ends use this — the Textual dashboard and the click-through HUD —
so event routing, startup catch-up, character detection and log following
behave identically in each.
"""

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional, Tuple

from ekco_parse import problems
from ekco_parse.config import Config, active_log_switch, character_from_log, initial_log
from ekco_parse.dps_engine import DpsEngine
from ekco_parse.loot_engine import LootEngine
from ekco_parse.models import CombatAction, HealAction, LootRecord
from ekco_parse.parser import LogParser
from ekco_parse.spawn_timers import same_zone
from ekco_parse.spells import SPELL_DB
from ekco_parse.tailer import LogTailer
from ekco_parse.timer_engine import TimerEngine

# EKCO_PARSE_STATE_DIR lets the test suite keep its replays out of the real state.
STATE_DIR = Path(os.environ.get("EKCO_PARSE_STATE_DIR") or Path.home() / ".local" / "state" / "ekco-parse")
LEVEL_STATE = STATE_DIR / "levels.json"
DEBUFF_STATE = STATE_DIR / "debuff_durations.json"
# A gap this long before "Welcome to EverQuest!" is treated as time spent camped.
MIN_OFFLINE_GAP_SEC = 20.0
FOLLOW_CHECK_SEC = 5.0
RE_CAMP_START = re.compile(r"^It will take you about (?P<sec>\d+) seconds to prepare your camp\.$")
RE_CAMP_ABORT = re.compile(r"^You abandon your preparations to camp\.$")
# After a quiet spell this long at startup, assume you were not playing.
MAX_QUIET_SEC = 1800.0
# A mob you have not damaged for this long is not the one that just died.
HURT_MOB_SEC = 300.0
# Only a pet calls anybody Master. Players are known by the channels mobs never use.
RE_PET_SPEAKS = re.compile(
    r"^(?P<name>[A-Z][\w`']*(?: [\w`']+){0,3}) (?:says|tells you),? '.*\b(?:Master|oh great one)\b[.!]*'$",
    re.IGNORECASE,
)
RE_PLAYER_SPEAKS = re.compile(
    r"^(?P<name>[A-Z][a-z]+) (?:tells the (?:group|guild|raid)|says out of character|auctions),? '"
)
RE_WHO_NAME = re.compile(r"^(?: ?AFK ?| ?<LINKDEAD> ?)?\[(?:\d+ [A-Za-z ]+|ANONYMOUS)\] (?P<name>[A-Z][a-z]+)\b")


def _write_state(path: Path, data: dict) -> None:
    """Write a state file whole: a reader never sees half of it."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, path)
    except OSError as e:
        problems.report(f"Saving {path.name}", e)


class LogSession:
    def __init__(self, config: Config):
        self.config = config
        self.dps_engine = DpsEngine(
            character_name=config.character_name,
            encounter_timeout_sec=config.encounter_timeout_sec,
            history_limit=config.history_limit,
        )
        self.timer_engine = TimerEngine(triggers_config=config.triggers)
        self.dps_engine.companions = self.timer_engine.companions
        # The game folder holds the spell list, beside the Logs folder.
        if not SPELL_DB.loaded:
            SPELL_DB.load(str(Path(config.log_dir).parent))
        self.loot_engine = LootEngine(history_limit=100)
        self.parser = LogParser(character_name=config.character_name)
        self.tailer: Optional[LogTailer] = None
        self.active_zone: str = config.default_zone
        # False until the log itself names a zone; the config default is a guess.
        self._zone_known = False
        self.is_tailing = False
        self.log_path: Optional[Path] = None
        self._last_log_timestamp: Optional[datetime] = None
        self._last_follow_check = 0.0
        # Mobs you or your pet damaged that have not died yet, the latest last.
        self._hurt: Dict[str, Tuple[str, datetime]] = {}
        self._last_mob_death: Optional[datetime] = None
        self._catchup_until: Optional[int] = None
        # Live camp detection: buffs freeze in EQ while you are logged out.
        self._camp_deadline: Optional[float] = None
        self.offline = False
        if config.character_level:
            self.timer_engine.set_caster_level(config.character_level)
        # Real durations of mob debuffs on you, learned from land->fade pairs.
        try:
            self.timer_engine.learned_debuff_seconds.update(json.loads(DEBUFF_STATE.read_text()))
        except (OSError, ValueError):
            pass
        self.timer_engine.on_learned_debuff = self._save_debuff_durations

    # ── character ────────────────────────────────────────────────────────
    @property
    def character_name(self) -> str:
        return self.parser.character_name

    def _set_character(self, name: str) -> None:
        self.parser.character_name = name
        self.dps_engine.character_name = name
        level = self.config.character_level or self._load_levels().get(name)
        if level:
            self.timer_engine.set_caster_level(level)

    def _load_levels(self) -> dict:
        try:
            return json.loads(LEVEL_STATE.read_text())
        except (OSError, ValueError):
            return {}

    @staticmethod
    def _save_debuff_durations(learned: dict) -> None:
        _write_state(DEBUFF_STATE, learned)

    def _remember_level(self, name: str, level: int) -> None:
        if self.config.character_level:
            return  # an explicit config value wins
        self.timer_engine.set_caster_level(level)
        levels = self._load_levels()
        if levels.get(name) != level:
            levels[name] = level
            _write_state(LEVEL_STATE, levels)

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self, path: Optional[Path] = None, catchup=None) -> None:
        """Pick the log, recover state from its recent history, start tailing.

        ``catchup`` lets a front end interpose its own replay hook.
        """
        path = Path(path) if path else self._initial_log()
        self.log_path = path
        name = character_from_log(path)
        self._set_character(name or self.config.character_name)
        self._catchup = catchup or self.catchup_from_log
        if self.tailer:
            self.tailer.close()
        self.tailer = LogTailer(
            filepath=path, start_at_end=True, poll_interval_sec=self.config.poll_interval_sec
        )
        # Tail first, then catch up to that point: the replay takes a moment, and
        # what the game writes meanwhile is read by the first poll.
        self.is_tailing = self.tailer.open()
        self._catchup_until = self.tailer.position
        self._catchup(path)

    def _initial_log(self) -> Path:
        """The configured character's log, or a newer one if you last played someone else."""
        return initial_log(self.config)

    def follow_active_log(self) -> bool:
        """Switch logs when another character's log becomes the active one."""
        if not self.config.follow_active_log or not self.log_path:
            return False
        now = time.monotonic()
        if now - self._last_follow_check < FOLLOW_CHECK_SEC:
            return False
        self._last_follow_check = now
        latest = active_log_switch(self.config, self.log_path)
        if not latest:
            return False
        self.timer_engine.clear_all()
        self.dps_engine.end_active_encounter(reason="character_switch")
        self.active_zone = self.config.default_zone
        self._zone_known = False
        self._hurt.clear()
        self.start(latest, catchup=getattr(self, "_catchup", None))
        return True

    def catchup_from_log(self, target_log: Path) -> None:
        """Replay recent history to recover active buffs and correct timers."""
        if not target_log.exists():
            return
        try:
            with open(target_log, "rb") as f:
                size = f.seek(0, 2)
                if self._catchup_until is not None:
                    size = min(size, self._catchup_until)
                # Last 400KB (~6,000 lines, several hours of play)
                begin = f.seek(max(0, size - 400000))
                lines = f.read(size - begin).decode("utf-8", errors="replace").splitlines()
        except OSError as e:
            problems.report("Reading the log", e)
            return
        camping = False
        for line in lines:
            self._process_safely(line, update_recent=False)
            if "prepar" in line and "camp" in line:
                camping = "abandon" not in line
            elif "Welcome to EverQuest!" in line:
                camping = False
        # Remaining time = duration minus in-game time since landing. Standing
        # still writes no lines, so that runs to now; while you are camped out it
        # stops at the last line (on_login() moved created_at across earlier
        # camps). A mob respawns either way.
        now = datetime.now()
        last = self._last_log_timestamp or now
        playing = not camping and 0 <= (now - last).total_seconds() <= MAX_QUIET_SEC
        for tid, t in list(self.timer_engine.active_timers.items()):
            ref = now if playing or t.category == "respawn" else last
            t.remaining_seconds = t.total_seconds - (ref - t.created_at).total_seconds()
            if t.remaining_seconds <= 0:
                del self.timer_engine.active_timers[tid]
        self.offline = camping

    def tick(self, elapsed_seconds: float) -> None:
        """Advance timers by wall-clock time, pausing buffs while camped."""
        if self._camp_deadline and time.time() > self._camp_deadline:
            self.offline = True
        if self.offline:
            self.timer_engine.tick(elapsed_seconds, categories=("respawn",))
        else:
            self.timer_engine.tick(elapsed_seconds)
        self.dps_engine.check_inactivity()

    def poll(self) -> int:
        """Read and process new log lines; returns how many were read."""
        self.follow_active_log()
        if not self.tailer:
            return 0
        lines = self.tailer.read_available_lines()
        for line in lines:
            self._process_safely(line, update_recent=True)
        return len(lines)

    def _process_safely(self, line: str, update_recent: bool) -> None:
        """One line that trips a bug must not take the lines after it along."""
        try:
            self.process_line(line, update_recent=update_recent)
        except Exception as e:
            problems.report("A log line was skipped", e)

    # ── routing ──────────────────────────────────────────────────────────
    def process_line(self, line: str, update_recent: bool = True) -> None:
        parsed = self.parser.parse_line(line)
        if not parsed:
            return
        log_line, event = parsed
        ts = log_line.timestamp
        previous_ts = self._last_log_timestamp
        self._last_log_timestamp = ts

        for pattern in (RE_PET_SPEAKS, RE_PLAYER_SPEAKS, RE_WHO_NAME):
            m = pattern.match(log_line.message)
            if m:
                self.timer_engine.add_companion(m.group("name"))
                break

        self.timer_engine.process_line(log_line.message, ts)

        if update_recent:
            m = RE_CAMP_START.match(log_line.message)
            if m:
                self._camp_deadline = time.time() + int(m.group("sec")) + 5
            elif RE_CAMP_ABORT.match(log_line.message):
                self._camp_deadline = None

        if isinstance(event, CombatAction):
            self._note_damage(event, ts)
            if update_recent:
                self.dps_engine.process_combat_action(event)
            if event.actor.lower() == "you" and event.target.upper() != "YOU":
                self.timer_engine.set_current_target(event.target)
            elif event.target.upper() == "YOU" and event.actor:
                self.timer_engine.set_current_target(event.actor)
        elif isinstance(event, HealAction):
            if update_recent:
                self.dps_engine.process_heal(event)
        elif isinstance(event, LootRecord):
            if update_recent:
                self.loot_engine.record_loot(event)
        elif isinstance(event, dict):
            self._route_event(event, ts, previous_ts, update_recent)

    def _note_damage(self, action: CombatAction, ts: datetime) -> None:
        """Remember which mob you or your pet damaged last."""
        te = self.timer_engine
        mine = action.is_non_melee or action.actor.casefold() in ("you", self.character_name.casefold()) \
            or te.is_companion(action.actor)
        if action.is_miss or not mine or action.target.upper() == "YOU" or te.is_companion(action.target):
            return
        key = te._normalize_mob_name(action.target)
        self._hurt.pop(key, None)
        self._hurt[key] = (action.target, ts)

    def _mob_died(self, mob: str, slayer: str, ts: datetime, update_recent: bool) -> None:
        te = self.timer_engine
        if not te.is_companion(mob):
            self._last_mob_death = ts
        self._hurt.pop(te._normalize_mob_name(mob), None)
        if update_recent:
            self.dps_engine.on_mob_death(mob, slayer)
            self.loot_engine.record_kill(mob, slayer, ts)
        te.on_mob_slain(mob, self.active_zone, timestamp=ts)

    def _reward(self, ts: datetime, update_recent: bool, party: bool = False) -> None:
        """Faction or experience with no "slain" line: a mob died out of sight.

        P99 prints no slain line for a feared mob that a DoT finishes off, only what
        you get for it. A line that names the dead mob always comes just before. The
        mob is the last one you or your pet damaged, or with none, the only one your
        DoTs are on (their ticks are not logged). A party's experience may be for a
        kill elsewhere, so there the mob must have a DoT of yours running.
        """
        if self._last_mob_death and 0 <= (ts - self._last_mob_death).total_seconds() <= 1:
            return
        te = self.timer_engine
        dots = te.mobs_with_dots()
        hurt = [(key, mob) for key, (mob, at) in self._hurt.items()
                if (ts - at).total_seconds() <= HURT_MOB_SEC and not te.is_companion(mob)]
        if not hurt and len(dots) == 1:
            hurt = list(dots.items())
        if hurt and (not party or hurt[-1][0] in dots):
            self._mob_died(hurt[-1][1], "You", ts, update_recent)

    def _route_event(self, event: dict, ts: datetime, previous_ts: Optional[datetime],
                     update_recent: bool) -> None:
        etype = event.get("type")
        te = self.timer_engine
        if etype == "spell_cast":
            te.handle_spell_cast_start(event.get("caster", ""), event.get("spell", ""), ts)
        elif etype == "spell_interrupt":
            te.handle_spell_interrupt()
        elif etype == "spell_resist":
            te.handle_spell_resist(event.get("spell"))
        elif etype == "death":
            self._mob_died(event.get("mob", ""), event.get("slayer", "You"), ts, update_recent)
        elif etype == "faction":
            self._reward(ts, update_recent)
        elif etype == "player_death":
            self._hurt.clear()
            if update_recent:
                self.dps_engine.end_active_encounter(reason="player_death")
            te.on_player_death(play_sound=update_recent)
        elif etype == "experience":
            self._reward(ts, update_recent, party=event.get("party", False))
            if update_recent:
                self.loot_engine.record_exp(ts)
        elif etype == "coin_loot":
            if update_recent:
                self.loot_engine.record_coin_loot(event.get("money", ""), ts)
        elif etype == "zone_change":
            new_zone = event.get("zone") or self.active_zone
            moved = not same_zone(new_zone, self.active_zone)
            # "You have entered" is a real zone-in. A /who naming a different zone
            # means a zone-in was missed, unless the old zone was only the config
            # default guess at startup.
            if moved and (event.get("entered") or self._zone_known):
                te.on_zone_change(new_zone)
                self._hurt.clear()
            else:
                # Same zone (or first sighting): still drop leftovers from others.
                te.drop_other_zone_respawns(new_zone)
            if moved or not self._zone_known:
                self.active_zone = new_zone
            self._zone_known = True
        elif etype == "login":
            gap = (ts - previous_ts).total_seconds() if previous_ts else 0.0
            # If live ticking was already paused through the camp, only shift
            # created_at; otherwise also give the lost time back.
            te.on_login(gap if gap >= MIN_OFFLINE_GAP_SEC else 0.0,
                        adjust_remaining=not (update_recent and self.offline))
            self.offline = False
            self._camp_deadline = None
            self._hurt.clear()
            if update_recent:
                self.dps_engine.end_active_encounter(reason="login")
        elif etype == "level":
            self._remember_level(self.character_name, event["level"])
        elif etype == "who_row":
            if event.get("name", "").casefold() == self.character_name.casefold():
                self._remember_level(self.character_name, event["level"])
