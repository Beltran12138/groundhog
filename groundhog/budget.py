"""Cap how many prohibitions reach the model, and spend the freed room.

The finding this encodes, from a companion agent that had accumulated 17
permanent banned phrases plus ~60 cooling elements:

    Banning things fixes repetition and causes blandness.

Three mechanisms, all of which get worse the longer a system runs:

1. **Budget contention.** A small model has a finite instruction-following
   budget. Every prohibition spends some of it on *not* doing something, which
   is capacity that isn't going toward writing well. Past some count the output
   goes correct, safe, and dead.

2. **Semantic neighborhood collapse.** Models don't avoid a banned phrase, they
   avoid the region it lives in. Ban eight ways of saying "I miss you" and you
   haven't removed eight clichés, you've removed *sincere directness* — which
   is where the warmth was.

3. **Reverse anchoring.** Listing a phrase makes its tokens available. A
   self-check that says "make sure you didn't write X" is, mechanically, one
   more occurrence of X in the context.

So: rank prohibitions, keep a small hot set plus a bounded bulk list, report
what got dropped, and require that positive instructions aren't crowded out.
"""

# Past ~25 prohibitions in one prompt, small models start missing them anyway —
# so the marginal ban costs expressiveness and buys no compliance.
DEFAULT_MAX_PROHIBITIONS = 25
# A separate short list of the worst offenders outperforms one long list.
DEFAULT_MAX_HOT = 8
# Below this share of positive instructions, the prompt is all fence and no field.
DEFAULT_MIN_POSITIVE_RATIO = 0.3


class BudgetResult:
    def __init__(self, hot, bulk, dropped, positives, warnings):
        self.hot = hot
        self.bulk = bulk
        self.dropped = dropped
        self.positives = positives
        self.warnings = warnings

    @property
    def total_prohibitions(self):
        return len(self.hot) + len(self.bulk)

    def __repr__(self):
        return "<BudgetResult hot=%d bulk=%d dropped=%d positive=%d warn=%d>" % (
            len(self.hot), len(self.bulk), len(self.dropped),
            len(self.positives), len(self.warnings),
        )


class ConstraintBudget:
    def __init__(self, max_prohibitions=DEFAULT_MAX_PROHIBITIONS,
                 max_hot=DEFAULT_MAX_HOT,
                 min_positive_ratio=DEFAULT_MIN_POSITIVE_RATIO):
        self.max_prohibitions = max_prohibitions
        self.max_hot = max_hot
        self.min_positive_ratio = min_positive_ratio

    def allocate(self, prohibitions, positives=(), hot=()):
        """Split prohibitions into hot / bulk / dropped.

        prohibitions: full candidate list, most important first.
        hot:          items to force into the hot set (e.g. ``Ledger.hottest``).
        positives:    "write like this" instructions, which are *not* budgeted —
                      they're what the budget exists to protect.

        Dropped items are returned, never silently discarded: a system that
        quietly truncates its own constraints reads as "everything is enforced"
        when it isn't.
        """
        seen = set()
        hot_list = []
        for p in hot:
            if p not in seen and len(hot_list) < self.max_hot:
                hot_list.append(p)
                seen.add(p)

        remaining = [p for p in prohibitions if p not in seen]
        room = max(0, self.max_prohibitions - len(hot_list))
        bulk = remaining[:room]
        dropped = remaining[room:]

        warnings = list(self.audit(hot_list + bulk, positives))
        return BudgetResult(hot_list, bulk, dropped, list(positives), warnings)

    # ------------------------------------------------------------- audit

    def audit(self, prohibitions, positives=()):
        """Structural smells in a constraint set. Yields human-readable strings."""
        n = len(prohibitions)
        if n > self.max_prohibitions:
            yield ("%d prohibitions exceeds the budget of %d — the tail will be "
                   "ignored by the model whether or not you drop it."
                   % (n, self.max_prohibitions))

        if n:
            ratio = len(positives) / float(n + len(positives))
            if ratio < self.min_positive_ratio:
                yield ("only %d positive instructions against %d prohibitions "
                       "(%.0f%%). Prohibitions can push output away from bad, "
                       "never toward good — the persona has nothing to aim at."
                       % (len(positives), n, ratio * 100))

        # The failure that actually killed the source system: a ban list that had
        # grown to cover the persona's entire emotional register.
        affect = [p for p in prohibitions if _looks_affective(p)]
        if n and len(affect) >= max(3, n * 0.35):
            yield ("%d of %d prohibitions are direct expressions of feeling or "
                   "care (%s...). Banning a phrase suppresses its whole semantic "
                   "neighborhood — this is how a persona goes cold."
                   % (len(affect), n, ", ".join(repr(a) for a in affect[:3])))

        return


# Deliberately shallow and multilingual-ish: this is a smell detector meant to
# make you look, not a classifier meant to be trusted.
_AFFECT_MARKERS = (
    "miss you", "love you", "thinking of you", "wish you were",
    "take care", "don't stay up", "eat well", "get some sleep",
    "想你", "好想你", "抱抱", "别熬", "记得吃", "好好吃饭",
    "要是你在", "想到你", "注意身体", "早点睡",
)


def _looks_affective(phrase):
    p = str(phrase).lower()
    return any(m in p for m in _AFFECT_MARKERS)
