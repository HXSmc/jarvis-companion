"""Quick-ask endpoint: POST /ask — a question in, a terse single answer out.

Routed vault → web → brain (autopilot-0 spec §Q1): one Jev classifier call on
OpenRouter's Decisions API picks the route (keyword heuristic over the vault
when OpenRouter is unreachable/unconfigured), the vault path answers from
Obsidian snippets via one generative call (NOVAULT sentinel → web), the web
path runs a LOCAL CLI — `agy` (Antigravity) first, `claude -p` with WebSearch
as fallback (UNKNOWN sentinel → brain; owner rule 2026-10-06: no separate
search API) — and every failure lands on the bounded `claude -p` brain. Empty,
sentinel, or question-echoing replies are treated as "no answer" so the model
can never confabulate. `brain: "skip"` never calls the brain
— the jarvis-phone hard requirement. Secrets are never read by this module:
config goes through common.config, and the vault walk prunes `Secrets/`.
"""

from __future__ import annotations

import asyncio
import difflib
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from os import walk
from os.path import expanduser
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request

from common.config import DEFAULT_VAULT_PATH, read_section
from gateway.auth import require_bearer_any
from mac.voice import brain as _brain
from mac.voice import router as _voice_router

router = APIRouter()

# Dedicated pool (siri.py pattern): a timed-out thread never blocks the loop's
# default-executor shutdown or starves brain slots.
_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="jarvis-quick")

BRAIN_TIMEOUT_SECONDS = 15
ROUTER_TIMEOUT_SECONDS = 5.0
ANSWER_TIMEOUT_SECONDS = 20.0
# agy out of quota fails in ~3 s on every call; skip it for a while instead.
AGY_COOLDOWN_SECONDS = 1800
_agy_down_until = 0.0
WEB_TIMEOUT_SECONDS = 40  # shared deadline across both web attempts — total web time bounded to 40 s (iOS client waits 45 s)

DEFAULT_QUICK_MODEL = "google/gemini-2.5-flash-lite"
DEFAULT_ROUTER_MODEL = "typesafe/jev-1.13"

_DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"

TERSE_INSTRUCTION = "Answer with exactly the answer — one short sentence or phrase, no preamble."
NOVAULT = "NOVAULT"

# Imperative openers: a command for the local assistant, never a lookup — the
# brain gets it without spending a Jev call. Question words (what/who/…) never
# lead, so they can't trip this.
ACTION_VERBS = ("open", "close", "launch", "start", "stop", "run", "play", "pause",
                "search", "google", "send", "email", "text", "message", "call", "type",
                "click", "tap", "press", "scroll", "book", "buy", "order", "pay",
                "install", "download", "set", "turn", "wake", "shut", "restart",
                "reboot", "lock", "unlock", "show", "take")

_VAULT_ROOT = Path("~/Desktop/ObsidianVault").expanduser()
# .stversions holds Syncthing copies of every note: duplicates crowd out the real hits.
_EXCLUDED_DIRS = frozenset({"Secrets", ".obsidian", ".trash", ".stversions", ".git"})
_SNIPPET_BUDGET = 2500
_MAX_NOTES = 4
_SNIPPET_CONTEXT_LINES = 4

# Function words only — domain words (jarvis, port, nimbus, …) never go here.
STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "of", "in", "on", "to", "for",
    "and", "or", "nor", "but", "what", "which", "who", "whom", "whose", "when",
    "where", "how", "why", "does", "did", "done", "doing", "have", "has", "had",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
    "about", "into", "onto", "over", "under", "than", "then", "them", "they",
    "there", "their", "this", "that", "these", "those", "with", "from", "your",
    "yours", "much", "many", "some", "such", "only", "also", "just", "very",
})


# Short numeric codes (gym door PIN, locker code) the owner keeps in Secrets/:
# answered by a local, deterministic lookup, never an LLM (owner, 2026-11-02:
# "what's my FitHub pin" must work). Only a digits-only value on a line whose
# label says pin/passcode/code is ever spoken; lines naming a password, token,
# key or secret are skipped outright.
_CODE_Q_RE = re.compile(r"\b(?:pin|passcode|pass code|door code|access code|entry code)\b", re.IGNORECASE)
_CODE_VALUE_RE = re.compile(r"\b(?:pin|passcode|code)\b[^0-9\n]{0,80}?(\d{4,10})\b(?!\S*[A-Za-z])", re.IGNORECASE)
_NOT_A_CODE_RE = re.compile(
    r"password|passwd|token|secret|api|key|otp|2fa|mfa|recovery|backup|verif|unlock|puk|"
    r"sim\b|alarm|safe|iphone|ipad|phone|device|screen|laptop|mac\b|windows", re.IGNORECASE)
# Payment codes stay unspoken even when only the section heading names them.
_PAYMENT_RE = re.compile(r"bank|card|cvv|cvc|iban|visa|mastercard|amex|atm", re.IGNORECASE)
_CODE_WORDS = frozenset({"pin", "pins", "passcode", "pass", "code", "codes", "door", "access",
                         "entry", "number", "numbers", "num", "my", "me", "mine", "whats",
                         "what", "s", "tell", "is", "the"})
_SECRETS_DIR = _VAULT_ROOT / "Secrets"
# Which entry a bare "my pin" means is deployment-private: env, else no default.
DEFAULT_CODE_SUBJECT = os.environ.get("JARVIS_DEFAULT_CODE_SUBJECT", "")
_FILLER_WORDS = frozenset({"hey", "jarvis", "please", "give", "read", "say", "know", "remind",
                           "again", "out", "loud", "now", "you", "can", "could", "do", "i", "have",
                           "need", "get", "want", "find", "show", "open", "new", "note", "write",
                           "make", "put", "and", "in", "a", "it", "down", "save"})


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def code_lookup(q: str, secrets_dir: Path | None = None, spoken: bool = True) -> str | None:
    """'what's my FitHub pin' -> 'Your FitHub PIN is 1 2 3 4.' from Secrets/*.md, else None.

    spoken=False gives the written form for a note: 'FitHub PIN: 1234'.

    No network, no model: the digits never leave this process except as the
    reply. The subject is the line's label plus its `#` heading or `**title**`; a match needs
    one subject word (>=3 letters, not a pin/stop word) inside the squashed
    question, so 'fit hub' and 'fithub' both hit. Ties or no match -> None.
    """
    if not _CODE_Q_RE.search(q):
        return None
    # Owner, 2026-11-02: a bare "my pin" means the DEFAULT_CODE_SUBJECT PIN.
    subject = [w for w in re.findall(r"[a-z]+", q.lower())
               if w not in _CODE_WORDS and w not in STOPWORDS and w not in _FILLER_WORDS]
    if not subject and DEFAULT_CODE_SUBJECT:
        q = f"{q} {DEFAULT_CODE_SUBJECT}"
    root = secrets_dir if secrets_dir is not None else _SECRETS_DIR
    question = _squash(q)
    best: tuple[int, str, str] | None = None  # (score, name as written, digits)
    tie = False
    for path in sorted(root.glob("*.md")):
        try:
            lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        heading = ""  # the nearest `#` heading or `**Bold title**` line above
        for line in lines:
            if line.lstrip().startswith("#"):
                heading = line.strip("# ").strip()
                continue
            bold = re.match(r"\s*\*\*(.+?)\*\*", line)
            if bold:
                heading = bold.group(1)
                continue
            m = _CODE_VALUE_RE.search(line)
            if (not m or _NOT_A_CODE_RE.search(line[: m.start(1)])
                    or _PAYMENT_RE.search(f"{heading} {line[: m.start(1)]}")):
                continue
            # "FitHub" matches "fit hub" too: the question is squashed, the name is one word.
            hits = [w for w in re.findall(r"[A-Za-z]+", f"{heading} {line[: m.start(1)]}")
                    if len(w) >= 3 and w.lower() not in _CODE_WORDS
                    and w.lower() not in STOPWORDS and w.lower() in question]
            if not hits:
                continue
            score = sum(len(w) for w in hits)
            if best is None or score > best[0]:
                best, tie = (score, max(hits, key=len), m.group(1)), False
            elif score == best[0] and m.group(1) != best[2]:
                tie = True
    if best is None or tie:
        return None
    kind = "PIN" if re.search(r"\bpin\b", q, re.IGNORECASE) else "code"
    if not spoken:
        return f"{best[1]} {kind}: {best[2]}"
    digits = " ".join(best[2])  # digit by digit, so Siri never reads "four thousand..."
    return f"Your {best[1]} {kind} is {digits}."


@dataclass
class QuickAnswer:
    """The pinned /ask reply shape (W1 and jarvis-phone build on it)."""

    answer: str | None
    route: str  # "vault" | "web" | "brain"
    ms: int
    source: str | None

    def as_dict(self) -> dict:
        return {"answer": self.answer, "route": self.route, "ms": self.ms, "source": self.source}


def _settings() -> dict[str, str]:
    """Vault section keys via common.config — the only Secrets access here."""
    return read_section(expanduser(DEFAULT_VAULT_PATH)) or {}


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


def _keywords(q: str) -> list[str]:
    """Content words of the question: ≥4 letters, function words dropped."""
    return [t for t in re.findall(r"[a-z0-9]+", q.lower()) if len(t) >= 4 and t not in STOPWORDS]


# A spoken request that is work for a session, not a lookup (the Siri Shortcut
# starts a router task for these; siri.py). Work verbs only: lookup verbs
# (find, check, show, play) stay questions; "task: ..." forces a task.
TASK_VERBS = frozenset({
    "build", "fix", "make", "create", "write", "draft", "research", "plan", "review",
    "deploy", "update", "remind", "schedule", "cancel", "reply", "analyze", "analyse",
    "summarize", "summarise", "prepare", "organize", "organise", "clean", "delete",
    "generate", "design", "investigate", "translate", "audit", "debug", "refactor",
    "send", "email", "message", "book", "order", "install",
})
_POLITE_RE = re.compile(
    r"^(?:(?:hey|ok|okay)\W*\s*)?(?:jarvis\W*\s*)?(?:(?:can|could|would|will) you\s+|please\s+|go\s+and\s+)*",
    re.IGNORECASE,
)
_TASK_PREFIX_RE = re.compile(r"^(?:(?:new|start(?: a)?)\s+task\b|task\s*[:,\-])", re.IGNORECASE)


def is_task(text: str) -> bool:
    """'build me a landing page', 'can you research X', 'new task: …' → True; questions → False."""
    if _CODE_Q_RE.search(text):
        return False  # PIN/code questions stay on the local lookup
    t = _POLITE_RE.sub("", text.strip())
    if _TASK_PREFIX_RE.match(t):
        return True
    first = re.match(r"[a-z]+", t.lower())
    return bool(first and first.group(0) in TASK_VERBS)


def _is_action(q: str) -> bool:
    """True when the question opens with an imperative verb (ACTION_VERBS)."""
    first = re.match(r"[a-z0-9]+", q.strip().lower())
    return bool(first and first.group(0) in ACTION_VERBS)


_QUESTION_WORDS = re.compile(r"\b(who|what|when|where|which|how|why|whose|whom)\b", re.IGNORECASE)


_CLAUSE_SPLIT = re.compile(r"\b(?:and|also|then|but)\b", re.IGNORECASE)


def _extract_question(text: str) -> str:
    """Clauses are split on and/also/then/but (STT gives no punctuation); the
    cut point is the question word of the LAST clause containing one, extended
    backward over contiguous question clauses — and everything from that cut
    to the END of the utterance is kept, so a trailing clause without its own
    question word ("who are riaz and riaz", "…of nimbus and riaz") is
    never split away. No question word → the text unchanged."""
    clauses: list[tuple[int, str]] = []  # (start offset in text, clause)
    pos = 0
    for part in _CLAUSE_SPLIT.split(text):
        if not part.strip():
            continue
        start = text.find(part, pos)
        clauses.append((start, part))
        pos = start + len(part)
    last = None
    for i, (_start, clause) in enumerate(clauses):
        if _QUESTION_WORDS.search(clause):
            last = i
    if last is None:
        return text.strip()
    start, clause = clauses[last]
    matches = list(_QUESTION_WORDS.finditer(clause))
    cut = start + matches[-1].start()
    for clause_start, prev in reversed(clauses[:last]):
        if not _QUESTION_WORDS.search(prev):
            break  # non-question chatter stops the backward walk
        cut = clause_start
    return text[cut:].strip()


# ponytail: the owner's active company — one constant, no config, no list
DEFAULT_PROJECT = os.environ.get("JARVIS_DEFAULT_PROJECT", "project")
_DEFAULT_PROJECT_RE = re.compile(r"\b(?:my|the|our) project\b", re.IGNORECASE)
_FUZZY_MIN_RATIO = 0.5


def _project_tokens() -> set[str]:
    """Lowercase ≥4-letter tokens from Projects/*.md basenames (the note-name vocab)."""
    tokens: set[str] = set()
    projects = _VAULT_ROOT / "Projects"
    for path in projects.glob("*.md"):
        for part in re.split(r"[^A-Za-z0-9]+", path.stem):
            if len(part) >= 4:
                tokens.add(part.lower())
    return tokens


_PROJECT_PREPOSITIONS = frozenset({"of", "for", "about", "on", "at", "with", "in"})


def _resolve_project(q: str, tokens: set[str]) -> str:
    """'my/the/our project' → DEFAULT_PROJECT; an STT-variant token → the closest
    project token, but only when the shape says "project name": alphabetic, ≥4
    letters, not a stopword, not already a project token, directly after of/
    for/about/on/at/with/in or directly before "project", difflib-close
    (get_close_matches ≥ _FUZZY_MIN_RATIO), sharing the first 3 chars, and ≥2/3
    the length of the candidate — so 'nimbur' → 'nimbus' but 'note'/'deal'/
    '2025'/'audio' never move. Only the gated occurrence is rewritten (rebuild
    from the word list by index), never every twin of the word."""
    q = _DEFAULT_PROJECT_RE.sub(DEFAULT_PROJECT, q)
    words = re.findall(r"[a-z0-9]+", q.lower())
    for i, token in enumerate(words):
        if (len(token) < 4 or not token.isalpha()
                or token in tokens or token in STOPWORDS):
            continue
        if not ((i > 0 and words[i - 1] in _PROJECT_PREPOSITIONS)
                or (i + 1 < len(words) and words[i + 1] == "project")):
            continue
        # prefix filter FIRST: the raw closest match can be a wrong-prefix token
        # ("nimbur" → example at 0.6 beats nimbus at 0.545), which the prefix gate
        # would then reject outright instead of falling through to nimbus.
        sharing = sorted(p for p in tokens if p[:3] == token[:3])
        matches = difflib.get_close_matches(token, sharing, n=1, cutoff=_FUZZY_MIN_RATIO)
        if not matches:
            continue
        best = matches[0]
        if min(len(token), len(best)) * 3 < 2 * max(len(token), len(best)):
            continue
        # ponytail: residual ceiling — a preposition-led dictionary word that is
        # ≥2/3 the length of a project token ("with notebook" → "notekit") still
        # rewrites; upgrade path = a stoplist of common words.
        words[i] = best
    return " ".join(words)


def retrieve(q: str, vault_root: Path | None = None) -> tuple[list[str], tuple[int, int] | None]:
    """Pure-Python keyword walk of the vault (rg is not installed on this Mac).

    A note qualifies only when it contains ≥2 distinct keywords (≥1 when the
    question has a single keyword). Score = distinct keywords matched + 3 per
    keyword in the note's relative path/name + 1 per distinct keyword in the
    body; the top ≤4 notes become snippets (±4 lines around each note's
    best-matching line, ~2,500 chars total). Returns (snippets, best) where
    best is the top note's (distinct keywords matched, keywords in its
    path/name) — the heuristic router's input; None when nothing qualifies.
    `Secrets/`, `.obsidian/`, `.trash/` are pruned at any depth.
    """
    keywords = _keywords(q)
    root = vault_root if vault_root is not None else _VAULT_ROOT
    if not keywords:
        return [], None
    single = len(keywords) == 1
    scored: list[tuple[int, int, int, str]] = []  # (score, distinct, in_name, snippet)
    for dirpath, dirnames, filenames in walk(root):
        dirnames[:] = [d for d in dirnames if d not in _EXCLUDED_DIRS]
        for name in filenames:
            if not name.endswith(".md"):
                continue
            path = Path(dirpath) / name
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rel = str(path.relative_to(root)).lower()
            body = text.lower()
            in_name = {k for k in keywords if k in rel}
            in_body = {k for k in keywords if k in body}
            matched = in_name | in_body
            if len(matched) < 2 and not (single and matched):
                continue  # single-common-word matches are the false-positive source
            score = len(matched) + 3 * len(in_name) + len(in_body)
            lines = text.splitlines()
            best_i, best_count = 0, -1
            for i, line in enumerate(lines):
                count = sum(line.lower().count(k) for k in keywords)
                if count > best_count:
                    best_i, best_count = i, count
            snippet = "\n".join(
                lines[max(0, best_i - _SNIPPET_CONTEXT_LINES): best_i + _SNIPPET_CONTEXT_LINES + 1]
            )
            scored.append((score, len(matched), len(in_name), snippet))
    if not scored:
        return [], None
    scored.sort(key=lambda item: -item[0])
    snippets: list[str] = []
    budget = _SNIPPET_BUDGET
    for _score, _distinct, _in_name, snippet in scored[:_MAX_NOTES]:
        if budget <= 0:
            break
        part = snippet[:budget]
        snippets.append(part)
        budget -= len(part)
    _score, distinct, in_name, _snippet = scored[0]
    return snippets, (distinct, in_name)


def _openrouter(url: str, payload: dict, *, key: str, timeout_s: float) -> dict:
    """One blocking OpenRouter POST. The seam tests monkeypatch."""
    with httpx.Client(timeout=timeout_s) as client:
        resp = client.post(url, headers={"Authorization": f"Bearer {key}"}, json=payload)
        resp.raise_for_status()
        return resp.json()


def route_question(q: str, vault_hits: tuple[int, int] | None) -> str:
    """"vault" | "web" | "brain" — one Jev choice call, heuristic fallback.

    Jev is a classifier (no text generation), called via the Decisions API.
    Any failure/timeout/non-conforming reply → keyword heuristic: vault only
    when the best-matching note matched ≥2 distinct keywords with at least one
    in its path/name (`vault_hits` is retrieve()'s best tuple), else web.
    """
    settings = _settings()
    key = (settings.get("openrouter_key") or "").strip()
    if key:
        payload = {
            "model": (settings.get("router_model") or "").strip() or DEFAULT_ROUTER_MODEL,
            "state": {"question": q},
            "questions": {
                "route": {
                    "type": "choice",
                    "instructions": "Where should this question be answered?",
                    "criteria": {
                        "vault": "Personal or private facts the user's own notes would contain: "
                                 "their projects, keys, settings, preferences, plans, names.",
                        "web": "Current or public facts that need a web search.",
                        "brain": "Open-ended or complex tasks needing a full assistant.",
                    },
                }
            },
        }
        try:
            data = _openrouter(_DECISIONS_URL, payload, key=key, timeout_s=ROUTER_TIMEOUT_SECONDS)
            choice = data["answers"]["route"].get("choice")
            if choice in ("vault", "web", "brain"):
                return str(choice)
        except Exception:
            pass  # heuristic below — a dead OpenRouter never breaks routing
    return "vault" if vault_hits and vault_hits[0] >= 2 and vault_hits[1] >= 1 else "web"


def _content_text(data: dict) -> str:
    """Assistant text from a chat-completions reply ('' when malformed)."""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):  # Responses-style content blocks
        return "".join(b.get("text", "") for b in content if isinstance(b, dict)).strip()
    return ""


_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _norm(text: str) -> str:
    return " ".join(_NON_ALNUM.split(text.lower()))


# No-answer markers: the brain's own failure strings (mac/voice/brain.py) plus
# the terse refusals a web/vault model emits instead of an answer — normalised
# the same way as the reply, so "can't" matches "can t".
_FAILURE_PATTERNS = tuple(
    _norm(p)
    for p in (
        "the brain is unavailable", "brain unavailable", "not logged in",
        "cannot fulfill", "can't fulfill", "i cannot", "i can't", "as an ai",
        "i'm unable", "i am unable",
    )
)


def _is_answer(q: str, text: str | None) -> bool:
    """False for empty/sentinel/refusal replies and echoes of the question."""
    if not text:
        return False
    norm = _NON_ALNUM.sub(" ", text.lower()).strip()
    if not norm or norm in ("unknown", "novault"):
        return False
    if any(p in norm for p in _FAILURE_PATTERNS):
        return False
    qn = _NON_ALNUM.sub(" ", q.lower()).strip()
    return not (qn and (norm == qn or qn in norm))


_URL_RE = re.compile(r"https?://\S+")


def _vault_answer(q: str, snippets: list[str], model: str, key: str) -> str | None:
    """Terse answer from vault snippets; None on NOVAULT (→ web path)."""
    payload = {
        "model": model,
        "messages": [
            {
                "role": "system",
                "content": (
                    f"{TERSE_INSTRUCTION} If the notes do not contain the answer, "
                    f"reply with exactly {NOVAULT}."
                ),
            },
            {
                "role": "user",
                "content": f"Question: {q}\n\nNotes:\n" + "\n---\n".join(snippets),
            },
        ],
    }
    data = _openrouter(_CHAT_URL, payload, key=key, timeout_s=ANSWER_TIMEOUT_SECONDS)
    text = _content_text(data)
    if not _is_answer(q, text):  # empty, NOVAULT, or a question echo
        return None
    return text


def _web_prompt(q: str) -> str:
    """The pinned prompt both local web engines receive."""
    return (
        "Answer with exactly the answer and nothing else — no preamble, no "
        "markdown, one short sentence or phrase. Search the web if you need "
        "to. If you cannot find it, reply exactly UNKNOWN.\n\nQuestion: " + q
    )


def _parse_cli_stdout(stdout: str) -> tuple[str | None, str | None]:
    """(last non-empty line, quotes/backticks stripped, URL in it or None)."""
    for line in reversed(stdout.splitlines()):
        text = line.strip().strip('"`').strip()
        if text:
            match = _URL_RE.search(text)
            return text, match.group(0).rstrip(".,)") if match else None
    return None, None


def _agy_answer(q: str) -> tuple[str | None, str | None]:
    """Local `agy` (Antigravity) CLI with its own web search → (answer, source).

    Flag order is load-bearing: --dangerously-skip-permissions BEFORE
    --print; --print-timeout is never passed (the subprocess timeout below
    is the cap). AGY_KIND=quick tags the call for usage accounting.
    """
    global _agy_down_until
    if time.monotonic() < _agy_down_until:
        return None, None
    try:
        proc = subprocess.run(
            ["agy", "--dangerously-skip-permissions", "--print", _web_prompt(q)],
            capture_output=True,
            text=True,
            timeout=WEB_TIMEOUT_SECONDS,
            env={**os.environ, "AGY_KIND": "quick"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    if proc.returncode != 0:
        if "RESOURCE_EXHAUSTED" in proc.stderr or "quota" in proc.stderr.lower():
            _agy_down_until = time.monotonic() + AGY_COOLDOWN_SECONDS
        return None, None
    return _parse_cli_stdout(proc.stdout)


def _claude_web_answer(q: str, timeout_s: float = WEB_TIMEOUT_SECONDS) -> tuple[str | None, str | None]:
    """`claude -p` with WebSearch — brain.py's invocation style → (answer, source).

    timeout_s is the REMAINING share of _web_answer's shared deadline.
    Same slim config dir as the brain (~/.claude-jarvis-brain, owner-gated
    login), so until that one-time login this replies "Not logged in",
    which the sentinel check below treats as no answer.
    """
    argv = [
        "claude", "-p",
        "--tools", "WebSearch",
        "--mcp-config", '{"mcpServers":{}}',
        "--strict-mcp-config",
        "--setting-sources", "",
        "--no-session-persistence",
        "--append-system-prompt", TERSE_INSTRUCTION,
        "--max-turns", "3",
    ]
    env = {k: os.environ[k] for k in _brain._BRAIN_ENV_KEYS if k in os.environ}
    env["CLAUDE_CONFIG_DIR"] = str(_brain.BRAIN_CONFIG_DIR)
    scratch = tempfile.mkdtemp(prefix="jarvis-quick-web-")
    try:
        proc = subprocess.run(
            argv,
            input=_web_prompt(q),
            capture_output=True,
            text=True,
            cwd=scratch,
            env=env,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if proc.returncode != 0:
        return None, None
    return _parse_cli_stdout(proc.stdout)


async def _offload(fn, *args):
    """Run a blocking helper (vault walk / CLI / OpenRouter POST) off the event loop."""
    return await asyncio.get_running_loop().run_in_executor(_executor, partial(fn, *args))


async def _web_answer(q: str, engine: str) -> tuple[str | None, str | None]:
    """Local-CLI web answer: agy first (unless engine=="claude"), claude fallback.

    One shared deadline of WEB_TIMEOUT_SECONDS spans both attempts — the
    claude fallback gets only the remaining time and is skipped when under
    5 s remain, so total web time is bounded to WEB_TIMEOUT_SECONDS. Any
    no-answer (CLI missing, non-zero exit, timeout, empty stdout, UNKNOWN,
    refusal, question echo) falls through to the next engine and finally to
    None → the caller's brain fallback. Stderr and progress chatter never
    ship as an answer.
    """
    deadline = time.monotonic() + WEB_TIMEOUT_SECONDS
    if engine != "claude":
        answer, source = await _offload(_agy_answer, q)
        if _is_answer(q, answer):
            return answer, source
    remaining = deadline - time.monotonic()
    if remaining < 5:
        return None, None
    answer, source = await _offload(_claude_web_answer, q, remaining)
    if _is_answer(q, answer):
        return answer, source
    return None, None


async def _brain_answer(
    q: str, skip: bool, start: float, context: str | None = None
) -> QuickAnswer:
    """Bounded brain fallback (siri.py executor pattern). Skip → no brain call.

    The toolless brain can never know vault facts by itself, so vault snippets
    ride along as prompt context when available."""
    if skip:
        return QuickAnswer(None, "brain", _ms(start), None)
    prompt = f"{TERSE_INSTRUCTION} {q}"
    if context:
        prompt = (f"{TERSE_INSTRUCTION} Answer from the notes when they contain the answer.\n"
                  f"Notes:\n{context}\n\nQuestion: {q}")
    # brain.reply keyword-routes its whole input to PC commands; notes text
    # ("Memory", "spec") made it answer "the PC is off". Only q may route.
    brain_fn = _brain.run_claude if context and _voice_router.route(q) is None else _brain.reply
    try:
        text = await asyncio.wait_for(
            asyncio.get_running_loop().run_in_executor(
                _executor, brain_fn, prompt, BRAIN_TIMEOUT_SECONDS
            ),
            timeout=BRAIN_TIMEOUT_SECONDS,
        )
        if text and _is_answer(q, str(text)):  # run_claude returns None on timeout
            return QuickAnswer(str(text), "brain", _ms(start), None)
    except Exception:
        pass  # Timeout or any brain failure: the caller gets an answer, never a 500.
    return QuickAnswer(None, "brain", _ms(start), None)


async def ask(q: str, brain: str = "auto", codes: bool = False) -> QuickAnswer:
    """Route one question vault → web → brain and answer it tersely.

    Two Jev-saving overrides run before the classifier: an imperative opener
    (ACTION_VERBS) is a command for the brain, and a strong vault match (best
    note ≥2 distinct keywords with ≥1 in its path/name) goes straight to the
    vault — Jev misroutes those (a stranger's name for an owner-fact question).
    """
    start = time.monotonic()
    skip = brain == "skip"
    # codes=True only for a proven owner device (iOS app token, or siri.py's iPhone check).
    code = await _offload(code_lookup, q) if codes else None
    if code:
        return QuickAnswer(code, "vault", _ms(start), None)
    # Action check on the RAW utterance, before any extraction — trailing
    # question clauses inside a command ("send riaz an email about what we
    # discussed") must not turn it into a lookup.
    # ponytail: imperative-led questions ("show me who founded nimbus") route
    # to the brain and return null under brain=skip; upgrade = tolerate a
    # trailing question clause in _is_action.
    if _is_action(q):
        return await _brain_answer(q, skip, start)
    q = _extract_question(q)
    q = _resolve_project(q, await _offload(_project_tokens))
    snippets, best = await _offload(retrieve, q)
    if isinstance(best, tuple) and best[0] >= 2 and best[1] >= 1:
        route = "vault"  # strong note match — vault-first, no Jev call
    else:
        route = await _offload(route_question, q, best)
    settings = _settings()
    key = (settings.get("openrouter_key") or "").strip()
    model = (settings.get("quick_model") or "").strip() or DEFAULT_QUICK_MODEL
    web_engine = (settings.get("web_engine") or "").strip().lower() or "agy"
    if route == "vault" and key:
        try:
            answer = await _offload(_vault_answer, q, snippets, model, key)
            if answer is not None:
                return QuickAnswer(answer, "vault", _ms(start), None)
            # NOVAULT/echo — the notes lack the answer; fall through to web.
        except Exception:
            pass  # vault OpenRouter failure → web/brain below
    if route in ("vault", "web") and web_engine != "off":
        answer, source = await _web_answer(q, web_engine)
        if answer is not None:
            return QuickAnswer(answer, "web", _ms(start), source)
        # Web no-answer: brain, unless skip pins the reply to a null web answer.
        if skip:
            return QuickAnswer(None, "web", _ms(start), None)
    return await _brain_answer(
        q, skip, start, context="\n---\n".join(snippets) if snippets else None
    )


@router.post("/ask", dependencies=[Depends(require_bearer_any("ios_token"))])
async def ask_endpoint(request: Request) -> dict:
    """`{"q": "...", "brain": "auto"|"skip"}` → QuickAnswer.as_dict().

    The body is read off the Request (not a Pydantic param) so POSTs without
    a Content-Type header work, same as /siri/hey.
    """
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail='expected JSON body {"q": "..."}')
    if not isinstance(body, dict):
        body = {}
    q = str(body.get("q") or "")
    brain_flag = str(body.get("brain") or "auto")
    if not q.strip():
        raise HTTPException(status_code=400, detail='expected JSON body {"q": "..."}')
    if brain_flag not in ("auto", "skip"):
        brain_flag = "auto"
    return (await ask(q, brain_flag, codes=True)).as_dict()
