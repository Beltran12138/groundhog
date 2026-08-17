"""Assemble the day's prompt.

Deliberately thin. The value in this library is the ledger, the budget and the
fact split — the rendering below is one reasonable arrangement of them, and you
should expect to replace `render` with your own once you know your persona.

Section order is not arbitrary: identity and material first (what to write),
constraints late (what not to), permissions last. Small models weight the tail
of a long prompt heavily, so ending on a wall of prohibitions is a good way to
get a message that is mostly about avoiding things.
"""

from datetime import date

from .budget import ConstraintBudget
from .wheel import scale_limit


class Composer:
    def __init__(self, ledger=None, wheel=None, budget=None, mood_compress=None):
        self.ledger = ledger
        self.wheel = wheel
        self.budget = budget or ConstraintBudget()
        self.mood_compress = mood_compress or {}

    def plan(self, day=None, prev_mood=None):
        """Roll today's shape without rendering. Useful for logging and tests."""
        day = day or date.today()
        genre = mood = None
        limit = None
        if self.wheel:
            genre, mood = self.wheel.roll(day, prev_mood)
            limit = scale_limit(genre.limit, mood, self.mood_compress)
        return {"day": day, "genre": genre, "mood": mood, "limit": limit}

    def build(self, persona, seeds=(), facts=(), prohibitions=(), positives=(),
              day=None, prev_mood=None, thread=None, extra_sections=()):
        """Return ``(prompt_text, plan)``.

        persona:      identity block, rendered verbatim at the top.
        seeds:        today's real external material (news, weather, feeds).
        facts:        ``Fact`` objects — the persona's *own* real situation.
                      When present they take the lead and ``thread`` steps aside;
                      two competing main threads make a scattered message.
        prohibitions: candidate ban list, most important first. Budgeted.
        positives:    "write like this" instructions. Not budgeted.
        thread:       fictional continuity beat, used only when no facts.
        """
        day = day or date.today()
        plan = self.plan(day, prev_mood)

        hot = self.ledger.hottest(day) if self.ledger else []
        alloc = self.budget.allocate(prohibitions, positives=positives, hot=hot)
        plan["budget"] = alloc

        L = []
        A = L.append

        A(persona.rstrip())
        A("")

        if plan["genre"]:
            A("[format] %s — at most %d characters." % (plan["genre"].name, plan["limit"]))
            if plan["genre"].note:
                A(plan["genre"].note)
            A("")
        if plan["mood"]:
            A("[mood] %s. Let this change what you write and how long it is, "
              "not just which adjectives you reach for. A flat day is allowed "
              "to produce a flat message." % plan["mood"])
            A("")

        if facts:
            f = facts[0]
            A("[what is actually going on with you today] This is real. Lead with it.")
            A("  - %s" % f.human)
            A("Say how it affected you and what you want done about it. You do "
              "not know the technical details and should not pretend to — no "
              "logs, error text, parameters, or file paths.")
            A("")
        elif thread:
            A("[continuity] %s" % thread)
            A("Move this forward a little. Your life is a serial, not a set of "
              "unrelated days.")
            A("")

        if seeds:
            A("[today's real material] Anchor at least one of these. Do not "
              "assert anything that contradicts them.")
            for s in seeds:
                A("  - %s" % s)
            A("")

        for section in extra_sections:
            A(section.rstrip())
            A("")

        if alloc.positives:
            A("[write like this]")
            for p in alloc.positives:
                A("  - %s" % p)
            A("")

        if alloc.hot:
            A("[worn out — using any of these is a failure]")
            A("  " + "  ".join(alloc.hot))
            A("")

        if alloc.bulk:
            A("[currently on cooldown, don't use]")
            A("  " + ", ".join(str(b) for b in alloc.bulk))
            A("")

        # The licensed way out. Without it, a persona asked something it can't
        # know will invent an answer rather than break character — being unsure
        # feels like a bigger violation than being wrong.
        A("[you are allowed to not know]")
        A("  \"I can't see that from here\", \"I'm not sure\", \"I never figured "
          "it out\" are all in character. Real people say them constantly.")
        A("  Do not manufacture detail to close a gap: things that didn't "
          "happen, that you didn't see, that you didn't do. A short, plain "
          "message with nothing quotable in it beats an invented one.")
        A("")

        A("Output only the message itself. No preamble, no headings, no "
          "explanation of what you did.")

        return "\n".join(L), plan
