"""Title matching: words, and spec terms however they are spelled."""

import re
import unicodedata


def fold(s: str) -> str:
    """Lowercase and strip accents, so "Grün" and "gruen" compare equal."""
    return unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()


def norm(s: str) -> str:
    """Normalise a label for lookup: lowercase, strip accents, drop all spaces."""
    return "".join(fold(s).split())


_TOKEN_RE = re.compile(r"[a-z0-9]+")
# Ads fuse series and model number ("RTX4070"); split those so a keyword written
# with a space still matches, and the other way round.
_FUSED_RE = re.compile(r"^([a-z]{2,4})(\d{3,5})$")
# A number and its unit: sellers write the same storage size as "128GB",
# "128 GB", "128gb" or "256Gb", so a term given in one of those has to match all.
_NUM_UNIT_RE = re.compile(r"^(\d+)\s*([a-z]+)$")


def tokens(text: str) -> set:
    """Comparable word tokens of a title or keyword. Fused model codes are
    replaced by their parts on both sides, so "RTX4070" and "RTX 4070" match
    each other whichever one the keyword uses."""
    out = set()
    for token in _TOKEN_RE.findall(fold(text or "")):
        fused = _FUSED_RE.match(token)
        out.update(fused.groups() if fused else [token])
    return out


def query_forms(query: str) -> list[list[set]]:
    """Each word of a search query as acceptable token sets, so ``title_only``
    matches ``47mm`` and ``47 mm`` (or ``128GB`` and ``128 GB``) either way,
    and splits fused model codes like ``RTX4070``."""
    raw = _TOKEN_RE.findall(fold(query or ""))
    out: list[list[set]] = []
    i = 0
    while i < len(raw):
        tok = raw[i]
        fused = _FUSED_RE.match(tok)
        if fused:
            out.extend([[{part}] for part in fused.groups()])
            i += 1
            continue
        num_unit = _NUM_UNIT_RE.match(tok)
        if num_unit:
            number, unit = num_unit.groups()
            out.append([{f"{number}{unit}"}, {number, unit}])
            i += 1
            continue
        if tok.isdigit() and i + 1 < len(raw) and raw[i + 1].isalpha():
            number, unit = tok, raw[i + 1]
            out.append([{f"{number}{unit}"}, {number, unit}])
            i += 2
            continue
        out.append([{tok}])
        i += 1
    return out


def term_forms(term: str) -> list[set]:
    """The token sets a filter term may appear as. Alternatives separated by
    ``|`` match if any branch matches; a number with its unit is accepted fused
    or split ("128GB" and "128 GB")."""
    forms: list[set] = []
    for part in str(term).split("|"):
        folded = fold(part).strip()
        if not folded:
            continue
        match = _NUM_UNIT_RE.match(folded)
        if match:
            number, unit = match.groups()
            forms.extend([{f"{number}{unit}"}, {number, unit}])
        else:
            toks = tokens(folded)
            if toks:
                forms.append(toks)
    return forms


def _word_matches(tokens: set, word: str) -> bool:
    """Exact token match, or the tail of a German compound for alphabetic words
    of at least 3 characters ("kabel" catches "Ladekabel", while "7" never
    matches "47" and "mm" never matches "programm")."""
    if word in tokens:
        return True
    if len(word) >= 3 and word.isalpha():
        return any(token.isalpha() and token.endswith(word) for token in tokens)
    return False


def has_term(tokens: set, forms: list[set]) -> bool:
    """Whether a title (or ad text) carries a filter term. A word matches in
    full, or as the tail of a German compound ("kabel" catches "Ladekabel"), but
    never one that merely starts with it -- otherwise "pro" would throw away
    every "Prozessor" and be useless for separating an iPhone 13 from a 13 Pro."""
    return any(all(_word_matches(tokens, word) for word in form) for form in forms)
