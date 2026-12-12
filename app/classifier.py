"""Scored, explained, revisable classification.

The model (or offline reasoner) only TAGS evidence: supports/weakens, strong/weak,
with the fact it is based on. Code computes every score, so confidence numbers
are reproducible, auditable and can be calibrated on the eval set.
"""
from __future__ import annotations

import math
import re

TYPES = ["bug", "config", "feature", "enhancement"]
TYPE_LABEL = {"bug": "Bug", "config": "Configuration / operational issue", "feature": "New feature",
              "enhancement": "Enhancement to an existing feature"}

TEXT_CUES = {
    "bug": ["not working", "incorrect", "wrong", "broken", "error", "not matching", "fix", "not allowing",
            "not receiving", "failing", "crash", "mismatch", "showing incorrect", "stopped working", "no longer",
            "used to", "went off", "keeps spinning", "stuck", "not loading", "won't load", "after the release",
            "after the update", "since the deploy", "working again", "work again"],
    "config": ["slow", "not receiving", "delayed", "not sent", "pacing", "change the", "set the", "extend the"],
    "feature": ["we need", "need an option", "add a ", "add an ", "add the ", "please add", "would like", "need a feature", "new feature", "option to", "need ai",
                "we want", "be able to", "can we get", "can we have", "build ", "would be great", "would be nice",
                "ability to", "support for", "integrate", "we should have", "is it possible", "a way for",
                "i'd like", "could we"],
    "enhancement": ["improve", "better", "enhance", "faster", "more efficient", "also include", "as well",
                    "not just", "should also", "instead of", "show more", "make the", "add a column", "include the",
                    "in addition", "additionally", "also show"],
}


def is_request(text: str) -> bool:
    """Asks for something new or changed and reports no malfunction. Such a request must not be
    run through bug evaluators: the sandbox data has real bugs, and finding one would turn
    "can the dashboard show a weekly view?" into a bug report."""
    t = text.lower()
    has = lambda typ: any(c in t for c in TEXT_CUES[typ])
    asks = has("feature") or has("enhancement") or bool(ABILITY_QUESTION.search(t))
    return asks and not has("bug") and not MALFUNCTION.search(t)


# A negated action verb describes a malfunction even without a listed cue ("links are not opening",
# "app won't load", "can't log in"). Narrow verb list, so "we don't have this" is not caught.
MALFUNCTION = re.compile(r"\b(not|never|isn't|aren't|doesn't|don't|won't|can't|cannot|couldn't|unable to)\s+"
                         r"(be\s+)?(open|load|work|show|display|send|sav|connect|log|print|start|reach|receiv|appear|"
                         r"updat|sync|download|upload|submit|refresh|respond|ring|go through|get through)\w*")


# "Can calls be routed to agents who speak the customer's language?" asks for a capability. Seen
# offline: with no listed cue it was treated as a dialer bug and escalated.
ABILITY_QUESTION = re.compile(r"^\s*(can|could|is it possible|would it be possible|is there a way)\b(?!.*\b(fix|again|work)\b).*\?\s*$")


def text_tags(text: str) -> list[dict]:
    t = text.lower()
    tags = []
    if ABILITY_QUESTION.search(t) and not MALFUNCTION.search(t) and not any(c in t for c in TEXT_CUES["bug"]):
        tags.append({"target": "feature", "kind": "type", "dir": 1, "strength": "weak",
                     "text": "request asks whether something can be done", "source": "user"})
    m = MALFUNCTION.search(t)
    if m and not any(c in t for c in TEXT_CUES["bug"]):
        tags.append({"target": "bug", "kind": "type", "dir": 1, "strength": "weak",
                     "text": f"request describes a malfunction ('{m.group(0)}')", "source": "user"})
    for typ, cues in TEXT_CUES.items():
        for cue in cues:
            if cue in t:
                tags.append({"target": typ, "kind": "type", "dir": 1, "strength": "weak",
                             "text": f"request wording contains '{cue.strip()}'", "source": "user"})
    return tags


def weight(tag: dict, weights: dict) -> int:
    return tag["dir"] * int(weights.get(tag["strength"], 1))


def score(state: dict, weights: dict, extra_tags: list[dict] | None = None) -> tuple[dict, list[dict]]:
    """Return (type_shares, causes_with_scores). Pure function of the tags."""
    tags = state.get("tags", []) + (extra_tags or [])
    causes = [dict(c, score=0) for c in state.get("causes", [])]
    by_id = {c["id"]: c for c in causes}
    raw = {t: 0.0 for t in TYPES}
    for tg in tags:
        if tg.get("superseded"):
            continue
        if tg["kind"] == "type" and tg["target"] in raw:
            raw[tg["target"]] += weight(tg, weights)
        elif tg["kind"] == "cause" and tg["target"] in by_id:
            by_id[tg["target"]]["score"] += weight(tg, weights)
    for c in causes:
        if c["score"] > 0:
            raw[c["implies"]] += c["score"]
    exps = {t: math.exp(raw[t] / 2.0) for t in TYPES}   # temperature tuned on the eval set
    z = sum(exps.values())
    shares = {t: round(exps[t] / z, 3) for t in TYPES}
    causes.sort(key=lambda c: -c["score"])
    return shares, causes


def top_two(shares: dict) -> tuple[tuple[str, float], tuple[str, float]]:
    ranked = sorted(shares.items(), key=lambda kv: -kv[1])
    return ranked[0], ranked[1]


def commit_ok(shares: dict, cfg: dict) -> bool:
    (t1, s1), (_, s2) = top_two(shares)
    return s1 >= cfg.get("commit_share", 0.55) and (s1 - s2) >= cfg.get("commit_margin", 0.2)


def cause_confirmed(causes: list[dict]) -> dict | None:
    """A cause is confirmed when it has strong net support and a clear margin."""
    if not causes:
        return None
    c1 = causes[0]
    c2 = causes[1]["score"] if len(causes) > 1 else 0
    if c1["score"] >= 4 and c1["score"] - max(c2, 0) >= 3:
        return c1
    return None


def confidence_words(share: float) -> str:
    return "high" if share >= 0.8 else "moderate" if share >= 0.6 else "low"


def explain(state: dict, shares: dict, causes: list[dict]) -> str:
    (t1, s1), _ = top_two(shares)
    lead = causes[0] if causes and causes[0]["score"] > 0 else None
    ev = [tg for tg in state.get("tags", []) if tg["dir"] > 0 and tg["strength"] == "strong"
          and (lead and tg["target"] == lead["id"])][:3]
    if not ev:
        ev = sorted([tg for tg in state.get("tags", []) if tg["dir"] > 0 and tg["target"] == t1],
                    key=lambda tg: tg["strength"] != "strong")[:3]
    lines = [f"This looks like: **{TYPE_LABEL[t1]}** (confidence {confidence_words(s1)}, share {s1:.2f})."]
    if lead:
        lines.append(f"Leading explanation: {lead['label']} (score {lead['score']}).")
    for e in ev:
        lines.append(f"- Evidence: {e['text']} [{e['source']}]")
    alt = [c for c in causes[1:3] if c["score"] > -3]
    if alt:
        lines.append("What would change this: evidence for " + "; ".join(a["label"] for a in alt) + ".")
    return "\n".join(lines)
