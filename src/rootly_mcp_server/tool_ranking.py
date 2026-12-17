"""Rank tools for a plain-language task.

A tool's name is the most precise thing about it (``create_schedule_rotation``),
so most of the score is how well the task covers the name: its action and its
resource words. BM25 over the summary, route path and tags breaks ties and
catches tasks that use none of the name's words.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

# Words a task uses for a tool's action, keyed by the action the tool name starts with.
_ACTION_WORDS: dict[str, frozenset[str]] = {
    "list": frozenset(
        {"list", "all", "show", "find", "browse", "which", "who", "recent", "every", "open"}
    ),
    "get": frozenset({"get", "show", "read", "view", "fetch", "detail", "look", "see"}),
    "create": frozenset(
        {
            "create",
            "add",
            "new",
            "declare",
            "raise",
            "register",
            "make",
            "set",
            "configure",
            "post",
            "publish",
            "write",
            "give",
            "log",
            "invite",
        }
    ),
    "update": frozenset(
        {"update", "change", "edit", "modify", "set", "rename", "move", "adjust", "assign", "mark"}
    ),
    "patch": frozenset({"update", "change", "edit", "modify", "set", "add"}),
    "delete": frozenset({"delete", "remove", "drop", "archive", "destroy", "erase"}),
    "bulk": frozenset({"bulk", "many", "batch"}),
    "restart": frozenset({"restart", "reopen", "reactivate"}),
    "resolve": frozenset({"resolve", "close", "resolved", "closed"}),
    "acknowledge": frozenset({"acknowledge", "ack"}),
    "mitigate": frozenset({"mitigate", "mitigated"}),
    "cancel": frozenset({"cancel", "abort", "mistake"}),
    "mark": frozenset({"duplicate", "flag"}),
    "unmark": frozenset({"unmark", "unflag"}),
    "search": frozenset({"search", "find", "mention", "about", "containing", "query"}),
    "start": frozenset({"start", "begin", "kick", "launch"}),
    "run": frozenset({"run", "trigger", "execute"}),
    "snooze": frozenset({"snooze", "mute", "silence", "quiet"}),
    "escalate": frozenset({"escalate"}),
    "rotate": frozenset({"rotate", "regenerate", "roll"}),
    "check": frozenset({"check", "available", "availability"}),
    "find": frozenset({"find", "similar", "related", "like"}),
    "suggest": frozenset({"suggest", "recommend"}),
    "add": frozenset({"add", "include", "invite", "subscribe", "attendee"}),
    "remove": frozenset({"remove", "unassign", "unsubscribe", "drop", "take"}),
    "assign": frozenset({"assign", "appoint", "put"}),
    "attach": frozenset({"attach", "link", "tie", "connect"}),
    "detach": frozenset({"detach", "unlink", "separate"}),
    "ping": frozenset({"ping", "heartbeat", "check"}),
    "trigger": frozenset({"trigger", "fire"}),
    "duplicate": frozenset({"duplicate", "copy", "clone"}),
    "verify": frozenset({"verify", "confirm"}),
    "resend": frozenset({"resend"}),
    "leave": frozenset({"leave", "kick", "exit"}),
    "pause": frozenset({"pause", "hold"}),
    "resume": frozenset({"resume", "continue", "unpause"}),
    "stop": frozenset({"stop", "end", "halt"}),
    "revoke": frozenset({"revoke"}),
    "deliver": frozenset({"deliver", "redeliver", "retry"}),
    "triage": frozenset({"triage"}),
    "import": frozenset({"import"}),
    "collect": frozenset({"collect", "gather"}),
    "count": frozenset({"count", "how", "number"}),
    "generate": frozenset({"generate"}),
}
_ALL_ACTION_WORDS = frozenset().union(*_ACTION_WORDS.values())
_BM25_WEIGHT = 3.5
# Verbs that say little on their own: "mark it as resolved" means resolve.
_WEAK_VERBS = frozenset({"mark", "set", "make", "give"})

# Rootly's own vocabulary: a word a person uses -> words tool names use.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "timeline": ("event",),
    "retro": ("retrospective",),
    "pir": ("retrospective",),
    "trigger": ("run",),
    "execute": ("run",),
    "fix": ("solution",),
    "import": ("upsert", "bulk"),
    "sync": ("upsert", "bulk"),
    "upsert": ("upsert",),
    "notetaker": ("meeting", "recording"),
    "attendee": ("subscriber",),
    "similar": ("related",),
    "alike": ("related",),
    "parameter": ("param", "schema"),
    "argument": ("param", "schema"),
    "commander": ("role", "assign", "user"),
    "responder": ("user",),
    "person": ("user",),
    "people": ("user",),
    "member": ("user",),
    "rotation": ("schedule",),
    "cover": ("override",),
    "coverage": ("override", "shift"),
    "swap": ("override",),
    "handover": ("handoff",),
    "stakeholder": ("subscriber", "communication"),
    "subscribe": ("subscriber", "add"),
    "notify": ("subscriber", "notification"),
    "sev": ("severity",),
    "priority": ("severity", "urgency"),
    "monitor": ("heartbeat", "alert"),
    "noisy": ("alert",),
    "degraded": ("component", "status"),
    "outage": ("incident",),
    "maintenance": ("announcement",),
    "runbook": ("playbook",),
    "automation": ("workflow", "automation"),
    "permission": ("role",),
    "token": ("key",),
    "webhook": ("webhooks", "endpoint"),
    "transcript": ("meeting", "transcript"),
    "bridge": ("meeting",),
    "recording": ("meeting",),
    "owner": ("team",),
    "own": ("team",),
    "todo": ("action", "item"),
    "followup": ("action", "item"),
    "hours": ("metric", "shift"),
    "workload": ("metric",),
    "spend": ("metric",),
}

_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bon[\s_-]+call\b"), "oncall"),
    (
        re.compile(r"\bwho\s+am\s+i\b|\bmy\s+(?:own\s+)?(?:user|profile|account)\b"),
        "current user me",
    ),
    (re.compile(r"\baction[\s_]+items?\b"), "action_item"),
    (re.compile(r"post[\s_-]*mortems?|\bretrospectives?\b"), "retrospective"),
    (re.compile(r"\bstatus[\s_]+pages?\b"), "status_page"),
    (re.compile(r"\bright\s+now\b|\bcurrently\b"), "current"),
    (re.compile(r"\bshort\s+id\b"), "short_id"),
    (re.compile(r"\bip\s+allow\s*list\b|\ballow\s*list\b"), "ip_allowlist"),
    (re.compile(r"\bfollow[\s-]+ups?\b"), "followup"),
)

_STOPWORDS = frozenset(
    "a an the of for to in on at by with from and or my our me i is are was be it this that "
    "these those its into as please can could would should do does did how many much there "
    "their them they we you your someone something what happened".split()
)
_PREPOSITIONS = frozenset(
    "for of in on to from that which when with by across during under at so based".split()
)
_KEEP_ING = frozenset({"setting", "meeting", "something", "morning", "string", "thing"})
_IRREGULAR = {
    "people": "people",
    "policies": "policy",
    "statuses": "status",
    "aliases": "alias",
    "data": "data",
    "news": "news",
}


def _stem(word: str) -> str:
    if word in _IRREGULAR:
        return _IRREGULAR[word]
    if len(word) > 6 and word.endswith("ing") and word not in _KEEP_ING:
        root = word[:-3]
        if len(root) > 2 and root[-1] == root[-2] and root[-1] not in "ls":
            return root[:-1]
        return (
            root + "e"
            if root.endswith(
                ("ut", "at", "iz", "us", "dg", "ul", "rg", "nc", "rv", "iv", "ag", "ur", "ov", "rs")
            )
            else root
        )
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith(("sses", "shes", "ches", "xes")):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def _words(text: str) -> list[str]:
    text = text.lower()
    for pattern, replacement in _PHRASES:
        text = pattern.sub(f" {replacement} ", text)
    return [_stem(w) for w in re.findall(r"[a-z0-9]+(?:_[a-z0-9]+)*", text)]


def _split(words: Iterable[str]) -> list[str]:
    return [part for word in words for part in word.split("_") if part]


def _query_terms(words: Sequence[str]) -> list[str]:
    expanded = list(words)
    for word in words:
        expanded.extend(_stem(s) for s in _SYNONYMS.get(word, ()))
    return _split(expanded) + [w for w in expanded if "_" in w]


@dataclass(frozen=True)
class _Profile:
    actions: frozenset[str]
    nouns: tuple[str, ...]
    text: tuple[str, ...]
    fields: frozenset[str]


def _profile(name: str, summary: str, extra: Sequence[str], fields: Iterable[str]) -> _Profile:
    parts = _split(_words(name.replace("_", " ")))
    action = parts[0] if parts and parts[0] in _ACTION_WORDS else ""
    nouns = tuple(p for p in parts[1 if action else 0 :] if p not in _STOPWORDS)
    actions = {action} if action else set()
    # Creating a run is running the thing: create_workflow_run answers "run the workflow".
    if action == "create" and nouns and nouns[-1] == "run":
        actions.add("run")
    text = _split(_words(" ".join([name.replace("_", " "), summary, *extra])))
    field_words = {w for f in fields for w in _split(_words(f.replace("_", " "))) if w != "id"}
    return _Profile(
        frozenset(actions),
        nouns,
        tuple(t for t in text if t not in _STOPWORDS),
        frozenset(field_words - _STOPWORDS),
    )


class ToolRanker:
    """Built once per tool set; ``rank`` returns indexes into the given tools, best first."""

    def __init__(self, tools: Sequence[tuple[str, str, Sequence[str], Iterable[str]]]) -> None:
        self._names = [tool[0] for tool in tools]
        self._profiles = [_profile(*tool) for tool in tools]
        self._counts = [Counter(p.text) for p in self._profiles]
        self._avg_len = sum(len(p.text) for p in self._profiles) / max(len(self._profiles), 1)
        n = len(self._profiles)
        df: Counter[str] = Counter()
        noun_df: Counter[str] = Counter()
        for profile, counts in zip(self._profiles, self._counts, strict=True):
            df.update(counts.keys())
            noun_df.update(set(profile.nouns))
        self._idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self._noun_idf = {t: math.log(1 + n / f) for t, f in noun_df.items()}

    def _bm25(self, i: int, terms: Iterable[str]) -> float:
        counts, length = self._counts[i], len(self._profiles[i].text)
        score = 0.0
        for term in set(terms):
            tf = counts.get(term, 0)
            if tf:
                norm = tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * length / self._avg_len))
                score += self._idf.get(term, 0.0) * norm
        return score

    @staticmethod
    def _action_strength(words: Sequence[str]) -> dict[str, float]:
        """How strongly the task asks for each action; the first action word leads."""
        first = next((w for w in words if w in _ALL_ACTION_WORDS), None)
        strength: dict[str, float] = {}
        for word in words:
            for action, action_words in _ACTION_WORDS.items():
                if word in action_words:
                    weight = 0.6 if word in _WEAK_VERBS else 1.3 if word == first else 1.0
                    strength[action] = strength.get(action, 0.0) + weight
        top = max(strength.values(), default=0.0)
        return {action: value / top for action, value in strength.items()} if top else {}

    @staticmethod
    def _head_noun(words: Sequence[str]) -> str | None:
        """The last content word before the first preposition: "on-call schedules for X"."""
        cut = next((i for i, w in enumerate(words) if w in _PREPOSITIONS), len(words))
        if cut < len(words) and words[cut] == "of":
            return None
        content = [w for w in words[:cut] if w not in _STOPWORDS and w not in _ALL_ACTION_WORDS]
        return content[-1].split("_")[-1] if content else None

    def rank(self, query: str, limit: int) -> list[int]:
        all_words = _words(query)
        words = [w for w in all_words if w not in _STOPWORDS]
        terms = _query_terms(words)
        if not terms:
            return []
        term_set = set(terms)
        content = term_set - _ALL_ACTION_WORDS
        wanted = self._action_strength(words)
        head = self._head_noun(all_words)
        plural = any(_stem(w) != w for w in re.findall(r"[a-z]+", query.lower()))
        bm25 = [self._bm25(i, terms) for i in range(len(self._profiles))]
        top_bm25 = max(bm25, default=0.0) or 1.0
        scored: list[tuple[float, int]] = []
        for i, p in enumerate(self._profiles):
            if not p.nouns:
                continue
            weights = [self._noun_idf.get(n, 1.0) for n in p.nouns]
            hit = sum(w for n, w in zip(p.nouns, weights, strict=True) if n in term_set)
            if hit == 0 and not term_set & set(p.text):
                continue
            precision = hit / sum(weights)
            recall = len(content & set(p.nouns)) / max(len(content), 1)
            matched = [wanted[a] for a in p.actions if a in wanted]
            if matched:
                action = max(matched)
            elif "list" in p.actions and not wanted and plural:
                action = 0.6
            elif "get" in p.actions and not wanted:
                action = 0.3
            else:
                action = 0.0
            # "change the severity of an incident": severity is a field of update_incident.
            field_bonus = 0.7 if hit and (content - set(p.nouns)) & p.fields else 0.0
            head_bonus = 0.8 if head is not None and p.nouns[-1] == head else 0.0
            score = (
                4.0 * precision
                + 1.5 * recall
                + 1.6 * action
                + head_bonus
                + field_bonus
                + _BM25_WEIGHT * bm25[i] / top_bm25
            )
            scored.append((score, i))
        scored.sort(key=lambda s: (-s[0], len(self._names[s[1]])))
        return [i for _, i in scored[:limit]]
