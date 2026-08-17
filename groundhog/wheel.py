"""Vary the *shape* of messages, not just their words.

Token-level anti-repetition gets you new adjectives in the same paragraph. What
a reader actually notices after two weeks is that every message is the same
length, opens the same way, and lands the same beat. So: pick a genre, and let
the genre carry a length ceiling and a structural instruction.

Mood is a Markov chain rather than a fresh roll, because a persona whose mood
teleports every morning doesn't read as moody — it reads as random. Yesterday's
state is the prior for today's.

Everything here is seeded by date. Same day, same machine, same result — which
means you can regenerate a prompt to debug it without getting a different one.
"""

import random


class Genre:
    def __init__(self, name, weight, limit, note=""):
        self.name = name
        self.weight = weight
        self.limit = limit
        self.note = note

    def __repr__(self):
        return "<Genre %s w=%s limit=%s>" % (self.name, self.weight, self.limit)


def day_seed(day, salt=0):
    return day.year * 10000 + day.month * 100 + day.day + salt


def week_seed(day, salt=0):
    """Stable within an ISO week — for "N days per week" style quotas."""
    y, w, _ = day.isocalendar()
    return y * 100 + w + salt


def weighted_pick(rng, pairs):
    total = sum(w for _, w in pairs)
    r = rng.uniform(0, total)
    acc = 0.0
    for item, w in pairs:
        acc += w
        if r <= acc:
            return item
    return pairs[-1][0]


def days_this_week(day, count, salt=0, span=7):
    """Pick ``count`` weekdays, fixed for the whole ISO week.

    Use for anything that should happen *some* days but not every day. Rolling
    a fresh die each morning gives clumps and droughts; this gives a quota.
    """
    return set(random.Random(week_seed(day, salt)).sample(range(span), count))


class Wheel:
    """Genre roulette plus a mood chain."""

    def __init__(self, genres, mood_matrix=None, fixed=None):
        """
        genres:      list of ``Genre``.
        mood_matrix: ``{mood: {next_mood: weight}}``. Omit for no mood.
        fixed:       ``{weekday_int: genre_name}`` to pin certain days — e.g. a
                     long letter every Monday so the week has a spine.
        """
        self.genres = list(genres)
        self.mood_matrix = mood_matrix or {}
        self.fixed = fixed or {}

    def roll(self, day, prev_mood=None):
        """Return ``(genre, mood)`` for ``day``."""
        rng = random.Random(day_seed(day))

        pinned = self.fixed.get(day.weekday())
        genre = None
        if pinned:
            genre = next((g for g in self.genres if g.name == pinned), None)
        if genre is None:
            genre = weighted_pick(rng, [(g, g.weight) for g in self.genres])

        mood = None
        if self.mood_matrix:
            row = self.mood_matrix.get(prev_mood)
            if not row:
                row = {m: 1 for m in self.mood_matrix}
            mood = weighted_pick(rng, list(row.items()))

        return genre, mood


def scale_limit(limit, mood, compress=None):
    """Shrink the length ceiling for low-energy moods.

    A tired persona that still writes 600 polished words isn't tired. Letting
    the ceiling drop is most of what makes a mood legible — but scale it, don't
    clamp it to a constant, or every low day becomes exactly the same length.
    """
    compress = compress or {}
    return int(limit * compress.get(mood, 1.0))
