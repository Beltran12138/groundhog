from datetime import date, timedelta

import pytest

from groundhog import (
    ConstraintBudget, Fact, Genre, Ledger, Probe, Wheel, days_this_week, extract,
)
from groundhog.composer import Composer


# ------------------------------------------------------------------ extract

def test_extract_skips_sentence_initial_stopwords():
    """The bug this library exists partly to prevent: banning "New" quietly
    stops the persona from ever writing "New York" again."""
    got = extract("The show was good. New York is loud. Please come.")
    keys = {k for t, k in got if t == "propn"}
    assert "The" not in keys
    assert "New" not in keys
    assert "Please" not in keys


def test_extract_keeps_multiword_proper_nouns():
    got = extract("We went to see Agatha Christie's play.")
    assert ("propn", "Agatha Christie") in got


def test_extract_normalizes_possessives():
    """Otherwise one person occupies two ledger keys with independent cooldowns."""
    a = extract("Rosa's cat")
    b = extract("Rosa was there")
    assert {k for t, k in a if t == "propn"} == {k for t, k in b if t == "propn"}


def test_extract_lexicon_and_aliases():
    got = extract(
        "grabbed a bagel with Rosa, thought about that time in Lisbon",
        lexicon={"food": ["bagel"], "person": ["Rosa"]},
        extra={"memory": {"lisbon_trip": ["Lisbon", "that trip"]}},
    )
    assert ("food", "bagel") in got
    assert ("person", "Rosa") in got
    assert ("memory", "lisbon_trip") in got


# ------------------------------------------------------------------- ledger

def test_ledger_cooldown_expires(tmp_path):
    led = Ledger(tmp_path / "u.jsonl", cooldowns={"food": 10})
    day = date(2026, 1, 1)
    led.record_elements([("food", "ramen")], day=day)

    assert "ramen" in led.banned(day + timedelta(days=9)).get("food", set())
    assert "ramen" not in led.banned(day + timedelta(days=11)).get("food", set())


def test_ledger_does_not_extend_own_cooldown(tmp_path):
    """If a repeat pushed the cooldown forward, an element the persona keeps
    reusing would never become available again."""
    led = Ledger(tmp_path / "u.jsonl", cooldowns={"food": 10},
                 lexicon={"food": ["ramen"]})
    day = date(2026, 1, 1)
    led.record("had ramen", day=day)
    led.record("had ramen again", day=day + timedelta(days=3))

    assert "ramen" not in led.banned(day + timedelta(days=11)).get("food", set())


def test_ledger_available_filters_pool(tmp_path):
    led = Ledger(tmp_path / "u.jsonl", cooldowns={"place": 30})
    day = date(2026, 3, 1)
    led.record_elements([("place", "MoMA")], day=day)
    assert led.available("place", ["MoMA", "Whitney"], day) == ["Whitney"]


def test_ledger_prune_removes_polluted_rows(tmp_path):
    led = Ledger(tmp_path / "u.jsonl")
    day = date(2026, 3, 1)
    led.record_elements([("propn", "The"), ("propn", "Rosa")], day=day)
    removed = led.prune(lambda r: r["type"] == "propn" and r["key"] == "The")
    assert removed == 1
    assert "The" not in led.banned(day).get("propn", set())
    assert "Rosa" in led.banned(day).get("propn", set())


def test_ledger_survives_torn_line(tmp_path):
    p = tmp_path / "u.jsonl"
    p.write_text('{"day": "2026-01-01", "type": "food", "key": "ramen"}\n{"day": "2026-\n',
                 encoding="utf-8")
    led = Ledger(p, cooldowns={"food": 10})
    assert "ramen" in led.banned(date(2026, 1, 2)).get("food", set())


# ------------------------------------------------------------------- budget

def test_budget_drops_tail_and_reports_it():
    b = ConstraintBudget(max_prohibitions=5, max_hot=2)
    res = b.allocate(["p%d" % i for i in range(20)], hot=["hot1", "hot2"])
    assert res.total_prohibitions == 5
    assert len(res.dropped) == 17          # returned, never silently truncated


def test_budget_warns_when_prohibitions_swamp_positives():
    b = ConstraintBudget(max_prohibitions=50)
    res = b.allocate(["no %d" % i for i in range(20)], positives=["be specific"])
    assert any("positive instructions" in w for w in res.warnings)


def test_budget_flags_banning_the_emotional_register():
    """The actual failure mode: 11 of 17 bans were ways of expressing care."""
    b = ConstraintBudget()
    res = b.allocate(
        ["I miss you", "miss you so much", "don't stay up late",
         "did you eat", "wish you were here", "take care of yourself"],
        positives=["x", "y", "z"],
    )
    assert any("semantic neighborhood" in w for w in res.warnings)


def test_budget_hot_items_are_not_duplicated_into_bulk():
    b = ConstraintBudget(max_prohibitions=10, max_hot=3)
    res = b.allocate(["a", "b", "c", "d"], hot=["a", "b"])
    assert res.hot == ["a", "b"]
    assert "a" not in res.bulk and "b" not in res.bulk


# -------------------------------------------------------------------- wheel

def test_wheel_is_deterministic_per_day():
    w = Wheel([Genre("x", 1, 100), Genre("y", 1, 100)])
    day = date(2026, 5, 5)
    assert w.roll(day)[0].name == w.roll(day)[0].name


def test_wheel_honours_pinned_weekdays():
    w = Wheel([Genre("long", 1, 600), Genre("short", 99, 60)], fixed={0: "long"})
    monday = date(2026, 8, 17)
    assert monday.weekday() == 0
    assert w.roll(monday)[0].name == "long"


def test_weekly_quota_is_stable_within_a_week_and_changes_across():
    d1, d2 = date(2026, 8, 17), date(2026, 8, 19)   # same ISO week
    assert days_this_week(d1, 2) == days_this_week(d2, 2)
    assert len(days_this_week(d1, 2)) == 2
    assert days_this_week(d1, 2) != days_this_week(d1 + timedelta(days=7), 2)


# -------------------------------------------------------------------- facts

def test_probe_swallows_failing_checks():
    p = Probe()

    @p.check(kind="boom", human="everything is broken")
    def _():
        raise RuntimeError("probe is broken, message should still go out")

    @p.check(kind="ok", human="the mail is stuck", severity=3)
    def _ok():
        return 7

    facts = p.run()
    assert [f.kind for f in facts] == ["ok"]
    assert facts[0].count == 7
    assert len(p.errors) == 1


# ----------------------------------------------------------------- composer

def _composer(tmp_path):
    return Composer(
        ledger=Ledger(tmp_path / "u.jsonl"),
        wheel=Wheel([Genre("note", 1, 200)]),
    )


def test_technical_detail_never_reaches_the_prompt(tmp_path):
    prompt, _ = _composer(tmp_path).build(
        persona="You are Sam.",
        facts=[Fact("mail", human="my messages aren't getting through",
                    detail="getUpdates conflict: two pollers on one token")],
    )
    assert "my messages aren't getting through" in prompt
    assert "getUpdates" not in prompt
    assert "token" not in prompt


def test_real_facts_displace_the_fictional_thread(tmp_path):
    c = _composer(tmp_path)
    with_facts, _ = c.build(persona="p", thread="the class you're failing",
                            facts=[Fact("x", human="something real happened")])
    without, _ = c.build(persona="p", thread="the class you're failing")

    assert "something real happened" in with_facts
    assert "the class you're failing" not in with_facts
    assert "the class you're failing" in without


def test_permission_to_not_know_is_always_present(tmp_path):
    prompt, _ = _composer(tmp_path).build(persona="You are Sam.")
    assert "allowed to not know" in prompt


def test_positives_are_not_budgeted_away(tmp_path):
    c = Composer(ledger=Ledger(tmp_path / "u.jsonl"),
                 budget=ConstraintBudget(max_prohibitions=2))
    prompt, plan = c.build(
        persona="p",
        prohibitions=["no a", "no b", "no c", "no d"],
        positives=["be concrete", "let a dull day be dull"],
    )
    assert "be concrete" in prompt
    assert "let a dull day be dull" in prompt
    assert plan["budget"].dropped


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))


def test_extract_skips_sentence_initial_verbs():
    """Found by an end-to-end run: "Went with Rosa" banked "Went" for a week."""
    got = extract("Went to the studio. Took the long way. Anyway it rained.")
    keys = {k for t, k in got if t == "propn"}
    assert keys == set()


def test_normalize_handles_typographic_apostrophe():
    from groundhog.extract import normalize_propn
    assert normalize_propn("Rosa\u2019s") == "Rosa"
    assert normalize_propn("Rosa's") == "Rosa"
    assert normalize_propn("Warhol's Mother") == "Warhol's Mother"
