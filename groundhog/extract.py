"""Mine a sent message for the concrete things it used.

The ledger can only put an element on cooldown if it can see the element, so
this leans toward over-extraction: a false positive costs one cooldown window,
a miss costs a repeat the reader will notice.

Elements are `(type, key)` pairs. Types are yours to define — the lexicon is
passed in — with two built-in extractors that don't need one: proper nouns and
quoted titles.
"""

import re

# A capitalized word is *usually* a proper noun, but sentence-initial ordinary
# words look identical to a regex. Left unfiltered this poisons the ledger with
# entries like "The", "This", "New", "Please" — and a banned "New" means the
# persona quietly stops writing "New York". Filtering matters more than it looks.
PROPER_NOUN_RE = re.compile(r"\b[A-Z][A-Za-z'&.-]{2,}(?:\s+[A-Z][A-Za-z'&.-]{2,})*\b")
QUOTED_RE = re.compile(r"[《\"']([^》\"']{2,40})[》\"']")

STOPWORDS = {
    # determiners / conjunctions / prepositions that start sentences
    "the", "this", "that", "these", "those", "there", "then", "than",
    "and", "but", "for", "with", "from", "into", "onto", "over", "under",
    "above", "below", "after", "before", "between", "about", "around",
    # common sentence openers
    "please", "sorry", "thanks", "thank", "yes", "not", "now", "new", "old",
    "one", "two", "all", "any", "some", "our", "your", "his", "her", "its",
    "what", "when", "where", "which", "who", "why", "how", "here",
    "just", "only", "also", "even", "still", "very", "much", "more", "most",
    "was", "were", "are", "have", "has", "had", "did", "does", "can", "could",
    "would", "should", "will", "shall", "may", "might", "must",
    # generic nouns that are never worth a cooldown
    "album", "bar", "cafe", "class", "day", "night", "week",
    "email", "photo", "video", "song", "book", "film", "movie", "show",
    "good", "great", "nice", "okay", "well", "sure", "maybe",
    # past-tense verbs in sentence-initial position — same pollution class as
    # "The"/"This", and easy to miss: "Went with Rosa" banks "Went" for a week
    "went", "came", "took", "got", "said", "told", "saw", "made", "gave",
    "found", "left", "felt", "thought", "knew", "wanted", "needed", "tried",
    "kept", "put", "ran", "walked", "woke", "spent", "started", "stopped",
    "finished", "turned", "looked", "asked", "called", "wrote", "read",
    # sentence-initial adverbs
    "today", "tonight", "tomorrow", "yesterday", "anyway", "honestly",
    "actually", "finally", "apparently", "meanwhile", "besides", "instead",
}


def is_proper_noun(token, stopwords=STOPWORDS):
    """Multi-word phrases pass; single words must clear the stopword list."""
    if " " in token:
        return True
    return token.lower() not in stopwords


def normalize_propn(token):
    """Strip possessives and trailing punctuation before it becomes a key.

    Without this, "Agatha Christie" and "Agatha Christie's" are two separate
    ledger entries with independent cooldowns — so the persona can name the
    same person twice in a week and the ledger sees nothing wrong.
    """
    token = token.strip()
    # Straight and typographic apostrophes both count. The regex character
    # class only has the ASCII one today, but real material — news headlines,
    # museum catalogues — is full of U+2019.
    if token[-2:] in ("'s", "'S", "’s", "’S"):
        token = token[:-2]
    return token.rstrip("'’.-&").strip()


def extract(text, lexicon=None, stopwords=STOPWORDS, extra=None):
    """Return a set of ``(type, key)`` elements found in ``text``.

    lexicon:   ``{type: [surface forms]}``. Substring match, so it works for
               languages without word boundaries.
    extra:     ``{type: {id: [aliases]}}`` for things whose ledger key differs
               from its surface form — callback memories, mostly, where you
               want to cool down the *memory*, not each phrasing of it.
    """
    found = set()
    seen = set()

    for etype, words in (lexicon or {}).items():
        for w in words:
            if w and w in text:
                found.add((etype, w))
                seen.add(w.lower())

    for m in PROPER_NOUN_RE.findall(text):
        m = normalize_propn(m)
        if len(m) >= 3 and m.lower() not in seen and is_proper_noun(m, stopwords):
            found.add(("propn", m))

    for m in QUOTED_RE.findall(text):
        found.add(("title", m.strip()))

    for etype, groups in (extra or {}).items():
        for key, aliases in groups.items():
            if any(a and a in text for a in aliases):
                found.add((etype, key))

    return found
