"""Particles for the HUD: embers under a timer about to run out, a burst when it
does, sparks when a spell lands.

No Qt in here. The HUD says where things happen and draws what is in
``Effects.particles``; everything moves by the seconds passed to ``advance``.
"""

import math
import random
from dataclasses import dataclass
from typing import List, Optional, Tuple

Color = Tuple[int, int, int]

HOT: Color = (255, 72, 56)
AMBER: Color = (255, 176, 64)
READY: Color = (89, 255, 142)

# Embers fall only this close to the end, however early a spell starts to blink.
RAIN_SEC = 15.0


def urgency(remaining: float, window: float) -> float:
    """0 outside the window, rising to 1 as the timer reaches zero."""
    if window <= 0 or remaining >= window:
        return 0.0
    return min(1.0, 1.0 - max(0.0, remaining) / window)


def blink(now: float, remaining: float) -> float:
    """Brightness of a warning box, 0-1: two flashes a second, four at the end."""
    rate = 4.0 if remaining <= 3.0 else 2.0
    return 0.5 + 0.5 * math.sin(now * rate * 2.0 * math.pi)


def mix(a: Color, b: Color, share: float) -> Color:
    return tuple(round(x + (y - x) * share) for x, y in zip(a, b))  # type: ignore[return-value]


@dataclass
class Particle:
    x: float
    y: float
    vx: float
    vy: float
    gravity: float
    life: float       # seconds left
    ttl: float        # seconds it started with
    size: float
    color: Color

    @property
    def alpha(self) -> float:
        """Full for the first half of its life, then fading out."""
        return max(0.0, min(1.0, 2.0 * self.life / self.ttl))


class Effects:
    MAX_PARTICLES = 320

    def __init__(self, density: float = 1.0, rng: Optional[random.Random] = None):
        self.density = max(0.0, density)
        self.rng = rng or random.Random()
        self.particles: List[Particle] = []
        self._owed = 0.0

    def _add(self, **p) -> None:
        if len(self.particles) < self.MAX_PARTICLES:
            self.particles.append(Particle(**p))

    def _count(self, n: float) -> int:
        return round(n * self.density)

    def rain(self, x: float, y: float, width: float, color: Color, heat: float, dt: float) -> None:
        """Embers dropping off the lower edge of a row; ``heat`` 0-1 sets how many."""
        if heat <= 0.0:
            return
        r = self.rng
        self._owed += (14.0 + 56.0 * heat * heat) * self.density * dt
        while self._owed >= 1.0:
            self._owed -= 1.0
            ttl = r.uniform(0.8, 1.5)
            self._add(
                x=x + r.uniform(3.0, max(3.0, width - 3.0)), y=y + r.uniform(-2.0, 1.0),
                vx=r.uniform(-9.0, 9.0), vy=r.uniform(8.0, 30.0), gravity=70.0,
                life=ttl, ttl=ttl, size=r.uniform(2.2, 4.8),
                color=mix(color, HOT if r.random() < 0.5 else AMBER, r.uniform(0.3, 0.9)),
            )

    def burst(self, x: float, y: float, width: float, height: float, color: Color, n: int = 70) -> None:
        """A row coming apart: bits thrown out of all of it, then falling."""
        r = self.rng
        for _ in range(self._count(n)):
            ttl = r.uniform(0.6, 1.25)
            self._add(
                x=x + r.uniform(0.0, width), y=y + r.uniform(0.0, height),
                vx=r.uniform(-70.0, 70.0), vy=r.uniform(-85.0, 15.0), gravity=190.0,
                life=ttl, ttl=ttl, size=r.uniform(2.4, 5.4),
                color=mix(color, (255, 255, 255), r.uniform(0.0, 0.45)),
            )

    def sparkle(self, x: float, y: float, width: float, height: float, color: Color, n: int = 22) -> None:
        """A spell landing: a few sparks drifting up off the new row."""
        r = self.rng
        for _ in range(self._count(n)):
            ttl = r.uniform(0.35, 0.8)
            self._add(
                x=x + r.uniform(0.0, width), y=y + r.uniform(0.2, 1.0) * height,
                vx=r.uniform(-14.0, 14.0), vy=r.uniform(-42.0, -12.0), gravity=0.0,
                life=ttl, ttl=ttl, size=r.uniform(1.8, 3.6),
                color=mix(color, (255, 255, 255), r.uniform(0.3, 0.8)),
            )

    def advance(self, dt: float) -> None:
        for p in self.particles:
            p.life -= dt
            p.vy += p.gravity * dt
            p.x += p.vx * dt
            p.y += p.vy * dt
        self.particles = [p for p in self.particles if p.life > 0.0]
