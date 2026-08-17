"""Real material for the persona to be bothered by.

A recurring persona needs something to say every day. If you don't give it
something true, it will invent something — and invented troubles have no
stakes: the reader can't act on them, and if the persona has tool access it may
go try to act on them itself, which is how a companion ends up hunting the
filesystem for a file that never existed.

The split that matters:

    detail  — the technical truth. Yours. For logs, for you to act on.
    human   — how the persona would put it. The only thing rendered.

If the model sees "telegram getUpdates conflict, 2 pollers on one token", it
will write like an ops engineer, because that's what that sentence makes
available. If it sees "some of my messages aren't getting through to you", it
writes like a person — and the underlying complaint is still true, and you can
still go fix it.
"""


class Fact:
    """One true thing, in two registers."""

    def __init__(self, kind, human, detail="", severity=1, count=None):
        self.kind = kind
        self.human = human
        self.detail = detail
        self.severity = severity
        self.count = count

    def __repr__(self):
        return "<Fact %s sev=%s %r>" % (self.kind, self.severity, self.human[:40])

    def to_dict(self):
        return {
            "kind": self.kind, "human": self.human, "detail": self.detail,
            "severity": self.severity, "count": self.count,
        }

    @classmethod
    def from_dict(cls, d):
        return cls(
            kind=d.get("kind", ""), human=d.get("human", ""),
            detail=d.get("detail", ""), severity=d.get("severity", 1),
            count=d.get("count"),
        )


class Probe:
    """Turn signals you can measure into things a persona can say.

    Register checks that return a truthy value plus the ``Fact`` to raise:

        probe = Probe()

        @probe.check(kind="mail_stuck", severity=5,
                     human="some of my messages aren't getting through to you")
        def _():
            return count_conflicts_in_log()      # falsy → no fact

    A check that raises is swallowed, on purpose: a broken probe should cost you
    one day's material, not the day's message.
    """

    def __init__(self):
        self._checks = []
        self.errors = []

    def check(self, kind, human, severity=1, detail=""):
        def deco(fn):
            self._checks.append((kind, human, severity, detail, fn))
            return fn
        return deco

    def run(self):
        """Return facts, worst first."""
        facts = []
        self.errors = []
        for kind, human, severity, detail, fn in self._checks:
            try:
                value = fn()
            except Exception as exc:
                self.errors.append((kind, repr(exc)))
                continue
            if value:
                count = value if isinstance(value, int) else None
                facts.append(Fact(kind, human, detail, severity, count))
        facts.sort(key=lambda f: (-f.severity, -(f.count or 0)))
        return facts


def freshest(facts, day, stamped_day=None):
    """Drop facts that aren't from today.

    Yesterday's outage repeated as today's complaint is fabrication with extra
    steps. No fresh facts is a fine outcome — fall back to your fictional
    material and let the persona have an ordinary day.
    """
    if stamped_day is not None and stamped_day != day:
        return []
    return list(facts)
