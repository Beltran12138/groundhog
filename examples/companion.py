"""A daily companion, wired end to end.

This is the shape of the system groundhog was extracted from, with the persona
swapped out: one message a day, same recipient, indefinitely. That cadence is
what makes repetition a real problem — reactive chatbots never hit it.

Run it to see today's prompt:

    python examples/companion.py
"""

from datetime import date

from groundhog import (
    Composer, ConstraintBudget, Fact, Genre, Ledger, Probe, Wheel,
    days_this_week,
)

# --------------------------------------------------------------------- persona

PERSONA = """You are Sam, writing your daily message to a friend who lives
eight time zones away. You are a second-year grad student, perpetually behind
on one particular class, and you write the way you talk."""

# Surface forms whose reuse the ledger should track. Note what is NOT here:
# generic role words like "roommate", "classmate", "professor". Putting those in
# means a three-week cooldown on the persona *having* a roommate.
LEXICON = {
    "place": ["the library", "the studio", "Whitney", "MoMA", "the co-op"],
    "person": ["Rosa", "Nathan", "Elizabeth"],
    "food": ["bagel", "cold brew", "ramen", "dumplings"],
    "activity": ["the gym", "thesis", "critique"],
}

# --------------------------------------------------------------------- format

GENRES = [
    Genre("long letter", 25, 600, "Several things, room to breathe. Still bound by everything below."),
    Genre("fragment", 15, 100, "Two or three sentences, sent without thinking."),
    Genre("complaint", 10, 220, "One thing that annoyed you, in full. Don't mention them at all."),
    Genre("question", 10, 180, "Mostly asking them something specific. Require an answer."),
    Genre("late night", 8, 300, "Out of order, unpolished. Do not land it neatly."),
    Genre("secondhand", 8, 400, "Someone else's story. You're just the narrator."),
    Genre("annoyed", 7, 150, "You're irritated they haven't replied. Don't soften it at the end."),
    Genre("one thing", 10, 60, "A single concrete object or moment. Nothing else."),
    Genre("planning", 7, 300, "Working out logistics. Include dates and numbers."),
]

MOODS = {
    "steady":  {"steady": 4, "up": 2, "low": 1, "irritable": 1, "tired": 2, "clingy": 2, "distant": 1},
    "up":      {"steady": 4, "up": 2, "low": 1, "irritable": 1, "tired": 3, "clingy": 2, "distant": 1},
    "low":     {"steady": 3, "up": 1, "low": 3, "irritable": 2, "tired": 3, "clingy": 2, "distant": 2},
    "irritable": {"steady": 3, "up": 1, "low": 2, "irritable": 3, "tired": 3, "clingy": 1, "distant": 2},
    "tired":   {"steady": 4, "up": 1, "low": 2, "irritable": 2, "tired": 3, "clingy": 2, "distant": 2},
    "clingy":  {"steady": 4, "up": 2, "low": 1, "irritable": 1, "tired": 2, "clingy": 2, "distant": 2},
    "distant": {"steady": 3, "up": 1, "low": 2, "irritable": 2, "tired": 2, "clingy": 2, "distant": 2},
}

# Low-energy days get shorter, not just sadder.
MOOD_COMPRESS = {"tired": 0.6, "distant": 0.6, "irritable": 0.75}

# Monday / Wednesday / Friday get the long form, so the week has a spine.
FIXED = {0: "long letter", 2: "long letter", 4: "long letter"}

# --------------------------------------------------------------- constraints

# Openers that were template-like regardless of content. Note these are *forms*,
# not feelings — "I miss you" is not on this list, and that is the whole point.
# See ConstraintBudget.audit for what happens when it creeps back on.
PERMANENT_BANS = [
    "it's eight in the morning here",
    "I just woke up",
    "sitting by the window with coffee",
]

# The half of the prompt that prohibitions can't do. Keep this list at least as
# long as your hot-ban list or the persona has nothing to aim at.
POSITIVES = [
    "Start from a specific thing that happened, not from a feeling about it.",
    "One concrete noun beats three adjectives.",
    "If today was boring, say so and stop. Ordinary days are allowed.",
    "You are allowed to disagree with them, and to be wrong.",
]

# ------------------------------------------------------------------- probes

probe = Probe()


@probe.check(kind="mail_stuck", severity=5,
             human="some of what I sent you never actually got there",
             detail="two pollers competing for one bot token")
def _mail_stuck():
    # Replace with a real measurement. Returning a count sets Fact.count.
    return 0


@probe.check(kind="sources_down", severity=2,
             human="half the sites I read every morning just wouldn't load",
             detail="feed fetcher: 6+ sources failed")
def _sources_down():
    return 0


# ---------------------------------------------------------------------- run

def main():
    today = date.today()

    ledger = Ledger("state/used.jsonl", lexicon=LEXICON)
    wheel = Wheel(GENRES, mood_matrix=MOODS, fixed=FIXED)
    composer = Composer(
        ledger=ledger,
        wheel=wheel,
        budget=ConstraintBudget(max_prohibitions=25, max_hot=8),
        mood_compress=MOOD_COMPRESS,
    )

    # Real troubles lead on two days a week. Every day and the persona is a
    # status page; never, and you're back to inventing problems.
    facts = []
    if today.weekday() in days_this_week(today, count=2):
        facts = probe.run()

    banned = ledger.banned(today)
    cooling = [k for keys in banned.values() for k in sorted(keys)]

    prompt, plan = composer.build(
        persona=PERSONA,
        seeds=[
            "[museum] Whitney announces a Charles Ray retrospective for spring",
            "[weather] 31C and humid, third day",
        ],
        facts=facts,
        prohibitions=PERMANENT_BANS + cooling,
        positives=POSITIVES,
        thread="the stats class you're failing — problem set 4 is due Thursday",
        day=today,
        prev_mood="steady",
    )

    print(prompt)
    print("\n" + "=" * 60)
    print("plan:", plan["genre"], plan["mood"], "limit=%s" % plan["limit"])
    print("budget:", plan["budget"])
    for w in plan["budget"].warnings:
        print("  warning:", w)
    if plan["budget"].dropped:
        print("  dropped %d constraint(s) over budget: %s"
              % (len(plan["budget"].dropped), plan["budget"].dropped[:5]))

    # After you send it:
    #     ledger.record(text_that_was_sent)


if __name__ == "__main__":
    main()
