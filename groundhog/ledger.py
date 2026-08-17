"""Append-only record of what the persona has already used, with cooldowns.

The ledger is the point of this library. Frequency caps ("at most 5 messages a
day") don't stop repetition — they stop volume. What stops repetition is
remembering that you already used the Monet reference three weeks ago and that
it isn't available again until it has cooled off.

Cooldowns are per element *type*, not global, because the right forgetting rate
differs wildly: a shared memory is a scarce resource you should spend maybe four
times a year, while a food is fine to mention again in a fortnight.
"""

import json
import os
from datetime import date, datetime, timedelta

from .extract import extract

# Sensible starting points. Tune per persona — these came from a companion that
# sends one message a day, and a chattier cadence wants shorter windows.
DEFAULT_COOLDOWNS = {
    "memory": 90,    # callback to a shared past — the scarcest thing you have
    "artwork": 45,
    "title": 30,
    "food": 14,
    "phrase": 14,
    "activity": 14,
    "place": 10,
    "person": 10,
    "propn": 7,
}
FALLBACK_COOLDOWN = 30


def _today():
    return date.today()


def _parse_day(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


class Ledger:
    """JSONL of ``{"day": "YYYY-MM-DD", "type": ..., "key": ...}``.

    Append-only on purpose: the history is also the dataset you'll want when you
    go looking for why the persona got boring in week five.
    """

    def __init__(self, path, cooldowns=None, lexicon=None, extra=None):
        self.path = str(path)
        self.cooldowns = dict(DEFAULT_COOLDOWNS)
        if cooldowns:
            self.cooldowns.update(cooldowns)
        self.lexicon = lexicon or {}
        self.extra = extra or {}
        self._rows = self._load()

    # ---------------------------------------------------------------- io

    def _load(self):
        rows = []
        if not os.path.exists(self.path):
            return rows
        with open(self.path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue  # a torn write shouldn't take the whole ledger down
        return rows

    def _append(self, rows):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        self._rows.extend(rows)

    # ------------------------------------------------------------- write

    def record(self, text, day=None):
        """Mine a sent message and start each element's cooldown.

        Returns the newly recorded elements. Elements already on cooldown are
        not re-recorded — otherwise a persona that repeats itself would keep
        pushing its own cooldown forward and the element would never come back.
        """
        day = day or _today()
        elements = extract(text, self.lexicon, extra=self.extra)
        banned = self.banned(day)
        fresh = [
            {"day": day.isoformat(), "type": t, "key": k}
            for (t, k) in sorted(elements)
            if k not in banned.get(t, set())
        ]
        if fresh:
            self._append(fresh)
        return fresh

    def record_elements(self, elements, day=None):
        """Record ``(type, key)`` pairs directly, skipping extraction."""
        day = day or _today()
        rows = [{"day": day.isoformat(), "type": t, "key": k} for t, k in elements]
        if rows:
            self._append(rows)
        return rows

    # -------------------------------------------------------------- read

    def banned(self, day=None):
        """``{type: {keys still on cooldown}}`` as of ``day``."""
        day = day or _today()
        out = {}
        for r in self._rows:
            etype, key = r.get("type"), r.get("key")
            if not etype or not key:
                continue
            window = self.cooldowns.get(etype, FALLBACK_COOLDOWN)
            try:
                used = _parse_day(r["day"])
            except (KeyError, ValueError):
                continue
            if used + timedelta(days=window) > day:
                out.setdefault(etype, set()).add(key)
        return out

    def hottest(self, day=None, limit=8, types=None):
        """Most-repeated elements that are *currently* banned.

        Small models don't reliably hold a 60-item blacklist. Surfacing the
        handful the persona actually leans on, separately and first, works
        better than one long list — see ``ConstraintBudget``.
        """
        banned = self.banned(day)
        freq = {}
        for r in self._rows:
            t, k = r.get("type"), r.get("key")
            if not t or not k:
                continue
            if types and t not in types:
                continue
            if k in banned.get(t, set()):
                freq[k] = freq.get(k, 0) + 1
        return [k for k, _ in sorted(freq.items(), key=lambda kv: -kv[1])[:limit]]

    def available(self, etype, candidates, day=None):
        """Filter a candidate pool down to what has cooled off."""
        banned = self.banned(day).get(etype, set())
        return [c for c in candidates if c not in banned]

    def prune(self, predicate):
        """Rewrite the ledger, dropping rows where ``predicate(row)`` is true.

        For cleaning up after a bad extractor — e.g. stopword pollution that
        banned "The" for a month. Rewrites the file in place; back it up first.
        """
        keep = [r for r in self._rows if not predicate(r)]
        removed = len(self._rows) - len(keep)
        with open(self.path, "w", encoding="utf-8") as f:
            for r in keep:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        self._rows = keep
        return removed
