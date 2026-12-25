#!/usr/bin/env python3
"""
Validates a course folder against the rules this repo's README/AUTHORING.md
document, and that Yaaddi's own importer enforces — catches the mistakes a
CSV file can't catch on its own: dangling references, missing media, an
exercise with no main card, a too-long prompt, a duplicate card, an
orphaned deck with no cards, low explanation coverage, a main card whose
practice cards are all one type or itself true_false, a course leaning on
too few of the available card types (see KNOWN_TYPES), a course with too
much typing overall, a missing or
duplicate course id, an image (cover or card art) larger than
MAX_IMAGE_DIMENSION, a select_blank card with several "___" blanks whose
options do not split on "/" into one part per blank, and a course with no
narrated (media_card) cards at all — before you open a PR or import into
the app.

No dependencies beyond the standard library.

Usage:
    python validate_course.py <course-folder>            # one course, meta.json checks only
    python validate_course.py <course-folder> --source    # also check source/*.csv directly
    python validate_course.py --all --source              # every course at the repo root

A course folder is expected to look like:
    <name>/
      meta.json
      cover.png            (whatever meta.json's "image" points to)
      source/               (the actual course content — units.csv, cards.csv,
                              meta.csv, images/, media/ — checked via --source)

meta.json's "file" field must point at a real, committed zip in the course's
own folder (see README.md's "Delivery mechanism" note) — a missing file is
a hard error, not a warning: the app fetches it directly from
raw.githubusercontent.com, so a course whose zip isn't actually there is
not installable, full stop.

Exit code is non-zero if any check fails.
"""

import argparse
import colorsys
import csv
import io
import json
import os
import re
import struct
import sys
import zipfile

KNOWN_TYPES = {
    "multiple_choice", "true_false", "order", "select_blank", "multi_select",
    "match_pairs", "image_choice", "type_answer", "code_fill", "media_card",
    "image_occlusion", "numeric_answer", "command_output", "short_answer",
    "preview_card", "categorize", "spot_error", "listening_card",
    "reading_passage", "cloze_passage",
}
# `speech_recognition` (say-it-aloud, microphone) cards were removed from the app on 2026-10-08, so a course that
# still has one is unknown to KNOWN_TYPES and fails here instead of failing to import in the app.

# Typing is slower and more error-prone than tapping, so courses are
# expected to keep it rare — must match `requiresTyping` in the app's own
# src/cardTypes/*.tsx definitions (see src/domain/cardTypeMix.ts).
TYPING_TYPES = {"type_answer", "numeric_answer", "code_fill", "command_output", "short_answer"}
MAX_TYPING_CARD_RATIO = 0.1

# Cards must be short enough to read at a glance: a prompt under 10 words,
# and — for choice-list card types, where "options" are genuinely parallel
# short answer choices — each option under 3 words. A card that can't fit a
# real fact into that shape should be split into more cards (a main plus
# more practice cards), not padded past the limit. The one escape hatch:
# a card whose prompt+options TOTAL is at or under 10 words passes even if
# an individual option runs to 3+ words, since a short prompt can "spend"
# its budget on the options instead (e.g. a one-word prompt with a
# two-and-a-half-word option). This replaces the older, softer
# character-length heuristic (docs/TASKS.md T50.x) with a hard rule.
MAX_PROMPT_WORDS = 10
MAX_OPTION_WORDS = 3
MAX_TOTAL_WORDS = 10
# Owner 2026-12-21 (General Knowledge in Pictures): a place-name option written in full
# ("Rio de Janeiro, Brazil") is one thing to remember, not four, so a proper-noun place
# name may run to MAX_PLACE_WORDS words. Every word must be capitalised or a small joiner.
MAX_PLACE_WORDS = 4
_PLACE_JOINERS = {"de", "of", "del", "la", "al", "el", "the", "da", "do"}


def _is_place_name(option: str) -> bool:
    words = option.replace(",", " ").split()
    return 0 < len(words) <= MAX_PLACE_WORDS and all(w[:1].isupper() or w in _PLACE_JOINERS for w in words)

# Only these types hold genuinely parallel, human-read "pick one/some of
# these" choices in `options` — the per-option word check only makes sense
# for them. Other types repurpose the `options` column for structurally
# different data (match_pairs' `term=definition` pairs, order's ordered
# steps, code_fill/command_output's code-or-output text, numeric_answer's
# `value|tolerance|unit`, short_answer/type_answer's single accepted
# answer) where a "3 words per option" rule doesn't apply.
CHOICE_LIST_TYPES = {"multiple_choice", "multi_select", "image_choice", "select_blank", "media_card"}

# Card art is generated at 256x256 (generate_asset.py's default) and shown
# at small sizes throughout the app — anything larger is wasted bytes
# bundled into every course zip for no visible benefit.
MAX_IMAGE_DIMENSION = 256

# Card pictures are shown in a box 240 dp high (CardImage.tsx), about 650-720 px on a phone, so a 256 px photo is
# blown up almost 3x and looks soft. Card pictures may be up to 512 px (2x, sharp, small as JPEG); deck images
# (unit*.png) stay at 256 (owner 2026-12-18).
MAX_CARD_IMAGE_DIMENSION = 512

# The course cover is a deliberate exception: it fills a wide 2.4:1
# marketplace banner slot (MarketplaceScreen.tsx's cardImage style), so it's
# intentionally generated at 1024x432, not square — see
# reference_image_tts_generator / project_yaaddi_cover_image_aspect_ratio
# in the app repo's own session memory for why. A flat 256x256 cap would
# flag every correctly-generated cover as an error.
MAX_COVER_DIMENSION = (1024, 432)

# The app's own error/danger color is #FF4B4B (hue ~0°) — a course whose own
# brand color sits in the same red/red-adjacent band reads as an error state
# throughout the UI (course cards, progress rings, buttons), regardless of
# whether red happens to be the topic's genuine real-world brand color (git,
# emotional-intelligence were both real, previously-fixed instances of this).
# Matches the band the flashcard-course-reviewer agent's checklist already
# names — this hard-codes what used to be a manual, by-eye judgment call.
RED_HUE_BAND = ((340, 360), (0, 20))


def _hex_to_hue(hex_color):
    """Returns the hue in degrees [0, 360) for a "#RRGGBB" string, or None if
    it doesn't parse as one (validate_meta_csv reports that separately)."""
    value = (hex_color or "").strip().lstrip("#")
    if len(value) != 6:
        return None
    try:
        r, g, b = (int(value[i : i + 2], 16) / 255 for i in (0, 2, 4))
    except ValueError:
        return None
    h, _l, _s = colorsys.rgb_to_hls(r, g, b)
    return h * 360


def _in_red_band(hue):
    return any(lo <= hue < hi for lo, hi in RED_HUE_BAND)


def _validate_meta_csv_color(source_dir, report):
    """source/meta.csv's own "color" column (distinct from meta.json — see
    build_course_zip.py, which copies this CSV's color straight into the
    package the app imports). Only checked when the CSV/column exist; an
    unparseable value isn't flagged here since it isn't this check's job —
    the app-side import would already reject a genuinely malformed hex."""
    meta_csv_path = os.path.join(source_dir, "meta.csv")
    if not os.path.isfile(meta_csv_path):
        return
    with open(meta_csv_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return
    color = (rows[0].get("color") or "").strip()
    hue = _hex_to_hue(color)
    if hue is not None and _in_red_band(hue):
        report.error(
            f'source/meta.csv "color" ("{color}") falls in the red/red-adjacent band '
            f"(hue {round(hue)}°) — reads as an error state throughout the app's UI "
            "regardless of whether red is the topic's own real-world brand color; "
            "pick a color outside 340°-360°/0°-20° hue instead"
        )


EXAM_COLUMNS = ("exam_questions", "exam_minutes", "exam_pass_percent", "exam_types")
EXAM_QUESTION_TYPES = ("multiple_choice", "true_false")


def _validate_meta_csv_exam(source_dir, report):
    """source/meta.csv's optional course-exam columns (the app's "Test yourself"
    official format - app/src/lib/examConfig.ts): exam_questions, exam_minutes
    and exam_pass_percent must be whole numbers and either all set or all
    blank; exam_types (optional, "|"-separated) may only list multiple_choice
    and true_false. The app rejects a bad block at import, so catch it here."""
    meta_csv_path = os.path.join(source_dir, "meta.csv")
    if not os.path.isfile(meta_csv_path):
        return
    with open(meta_csv_path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        return
    row = {c: (rows[0].get(c) or "").strip() for c in EXAM_COLUMNS}
    if not any(row.values()):
        return
    for column, low, high in (
        ("exam_questions", 1, 200),
        ("exam_minutes", 1, 300),
        ("exam_pass_percent", 1, 100),
    ):
        value = row[column]
        if column == "exam_minutes" and not value:
            continue  # blank = the real exam has no time limit
        if not value:
            report.error(
                f'source/meta.csv "{column}" is blank but another exam column is set - '
                "exam_questions and exam_pass_percent must be set together (exam_minutes may be blank for an exam with no time limit)"
            )
        elif not value.isdigit() or not low <= int(value) <= high:
            report.error(
                f'source/meta.csv "{column}" ("{value}") must be a whole number from {low} to {high}'
            )
    if row["exam_types"]:
        for kind in row["exam_types"].split("|"):
            if kind.strip() not in EXAM_QUESTION_TYPES:
                report.error(
                    f'source/meta.csv "exam_types" lists "{kind.strip()}" - only '
                    + " and ".join(EXAM_QUESTION_TYPES)
                    + ' are allowed, separated by "|"'
                )


def _image_dimensions(path):
    """Reads width/height straight from a PNG or JPEG header, no dependency
    beyond the standard library. Returns None if the file isn't a
    recognized image or is too short to contain a valid header."""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                if len(head) < 24:
                    return None
                width, height = struct.unpack(">II", head[16:24])
                return width, height
            if head[:2] == b"\xff\xd8":
                # JPEG: scan markers for the first Start-Of-Frame segment,
                # which carries the actual pixel dimensions.
                f.seek(2)
                while True:
                    marker_prefix = f.read(1)
                    if not marker_prefix:
                        return None
                    if marker_prefix != b"\xff":
                        continue
                    marker = f.read(1)
                    while marker == b"\xff":
                        marker = f.read(1)
                    if not marker:
                        return None
                    marker_byte = marker[0]
                    if marker_byte in (0xD8, 0xD9) or 0xD0 <= marker_byte <= 0xD7:
                        continue
                    seg_len_bytes = f.read(2)
                    if len(seg_len_bytes) < 2:
                        return None
                    seg_len = struct.unpack(">H", seg_len_bytes)[0]
                    if 0xC0 <= marker_byte <= 0xCF and marker_byte not in (0xC4, 0xC8, 0xCC):
                        sof = f.read(5)
                        if len(sof) < 5:
                            return None
                        height, width = struct.unpack(">HH", sof[1:5])
                        return width, height
                    f.seek(seg_len - 2, io.SEEK_CUR)
            return None
    except OSError:
        return None


def _check_image_size(path, label, report, max_width=MAX_IMAGE_DIMENSION, max_height=None):
    """max_height defaults to max_width (a square cap); pass both explicitly
    for a non-square cap like the cover image's 1024x432 banner slot."""
    if max_height is None:
        max_height = max_width
    dims = _image_dimensions(path)
    if dims is None:
        return
    width, height = dims
    if width > max_width or height > max_height:
        report.error(
            f"{label} is {width}x{height}, larger than the "
            f"{max_width}x{max_height} limit — regenerate it at the right size"
        )


def _split_options(raw):
    """Splits an options cell on "|"; a backslash-escaped pipe (backslash then pipe) is a literal pipe
    inside one option (same rule as the app's csvImport splitOptions)."""
    if not raw:
        return []
    parts, current, i = [], "", 0
    while i < len(raw):
        if raw[i] == "\\" and raw[i + 1 : i + 2] == "|":
            current += "|"
            i += 2
            continue
        if raw[i] == "|":
            parts.append(current)
            current = ""
        else:
            current += raw[i]
        i += 1
    parts.append(current)
    return parts


def _word_count(text):
    """Words a learner has to read. A `code span` is one unit however it is spaced
    (adding the spaces a formatter wants must not make a card look wordy)."""
    return len(re.sub(r"`[^`\n]+`", "X", text or "").split())


def _slugify(text):
    """Same normalization the app's own lib/slugify.ts uses: lowercase,
    non-alphanumerics collapsed to single hyphens, trimmed."""
    out = []
    prev_hyphen = False
    for ch in (text or "").lower():
        if ch.isalnum():
            out.append(ch)
            prev_hyphen = False
        elif not prev_hyphen:
            out.append("-")
            prev_hyphen = True
    return "".join(out).strip("-")


def _looks_like_slug(course_id, reference_text):
    """True if course_id reads as a slugified version of reference_text (a
    title or folder name) — the heuristic behind the id-neutrality warning.
    An opaque id (UUID fragment, timestamp token) won't match; a
    slugified-title id will, since slugifying it again reproduces course_id."""
    reference_slug = _slugify(reference_text)
    if not reference_slug:
        return False
    normalized_id = course_id.strip().lower()
    return normalized_id == reference_slug or normalized_id == reference_slug.replace("-", "")


class Report:
    def __init__(self, label):
        self.label = label
        self.errors = []
        self.warnings = []
        self.infos = []

    def error(self, msg):
        self.errors.append(msg)

    def warn(self, msg):
        self.warnings.append(msg)

    def info(self, msg):
        self.infos.append(msg)

    def ok(self):
        return not self.errors

    def print(self):
        status = "OK" if self.ok() else "FAILED"
        print(f"\n=== {self.label}: {status} ===")
        for i in self.infos:
            print(f"  [info]  {i}")
        for e in self.errors:
            print(f"  [ERROR] {e}")
        for w in self.warnings:
            print(f"  [warn]  {w}")
        if not self.errors and not self.warnings:
            print("  no issues found")


def read_csv_text(text):
    return list(csv.DictReader(io.StringIO(text)))


def validate_meta_json(course_dir, report):
    meta_path = os.path.join(course_dir, "meta.json")
    if not os.path.isfile(meta_path):
        report.error("meta.json is missing")
        return None
    try:
        with open(meta_path, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception as e:
        report.error(f"meta.json is not valid JSON: {e}")
        return None

    # `or ""` guards against an explicit `"title": null` in the JSON, not just
    # a missing key — .get(key, "") only falls back to "" when the key is
    # absent, and still returns None (crashing the next .strip()) when it's
    # present but null.
    if not (meta.get("title") or "").strip():
        report.error('meta.json "title" is required and must be non-empty')

    # A course's stable identity — distinct from the folder it currently
    # lives in. Without it, renaming this folder later silently breaks
    # "check for updates" for everyone who already installed it (the app
    # has no other way to recognize this is the same course under a new
    # name). Hard error: every course in this repo has had one assigned
    # since T#154, so a missing id from here on is a real authoring mistake,
    # not a legacy gap to tolerate. Run `python ensure_course_ids.py` to
    # assign one. Uniqueness across courses is checked separately, in
    # `check_id_uniqueness` (only meaningful with --all).
    course_id = (meta.get("id") or "").strip()
    if not course_id:
        report.error(
            'meta.json has no "id" — course identity currently falls back to this folder\'s '
            'name, which breaks "check for updates" for existing installs if the folder is ever '
            "renamed. Run `python ensure_course_ids.py` to assign one."
        )
    elif _looks_like_slug(course_id, meta.get("title") or "") or _looks_like_slug(
        course_id, os.path.basename(course_dir)
    ):
        report.warn(
            f'meta.json "id" ("{course_id}") looks derived from the current title/folder name — '
            "ids must stay neutral and stable even after a retitle or rename, or \"check for "
            'updates\" silently breaks for existing installs. Prefer an opaque token (e.g. a UUID '
            "fragment) instead of a slugified name."
        )
    file_name = meta.get("file") or ""
    if not file_name.strip():
        report.error('meta.json "file" is required')
    else:
        file_path = os.path.join(course_dir, file_name)
        if not os.path.isfile(file_path):
            report.error(
                f'meta.json "file" points to "{file_name}", which doesn\'t exist — '
                "run build_course_zip.py and commit the result before publishing"
            )

    yaaddi_file = meta.get("yaaddiFile")
    if yaaddi_file is not None:
        if not isinstance(yaaddi_file, str) or not yaaddi_file.endswith(".yaaddi"):
            report.error('meta.json "yaaddiFile" must end in .yaaddi')
        else:
            yaaddi_path = os.path.join(course_dir, yaaddi_file)
            if not os.path.isfile(yaaddi_path):
                report.error(
                    f'meta.json "yaaddiFile" points to "{yaaddi_file}", which doesn\'t exist — '
                    "run build_course_zip.py and commit the result before publishing"
                )

    image = meta.get("image")
    if image:
        image_path = os.path.join(course_dir, image)
        if not os.path.isfile(image_path):
            report.error(f'meta.json "image" points to "{image}", which doesn\'t exist')
        else:
            _check_image_size(
                image_path,
                f'meta.json "image" ("{image}")',
                report,
                max_width=MAX_COVER_DIMENSION[0],
                max_height=MAX_COVER_DIMENSION[1],
            )

    return meta


# Fields a card can hold free-form prose/inline-code in — see app/src/lib/
# inlineCode.ts's own doc comment for the exact conventions this checks
# against: a single-backtick span (`` `docker run` ``) renders as styled
# inline code, and a triple-backtick fenced block (```python ... ```) renders
# as a multi-line colored code block; any other use of backticks is a mistake,
# not a format the app understands.
INLINE_CODE_CHECKED_FIELDS = ("prompt", "options", "explanation")
CONSECUTIVE_BACKTICKS_RE = re.compile("`{2,}")
FENCED_CODE_BLOCK_RE = re.compile(r"```(?:\w+)?\n?.*?```", re.DOTALL)


def _check_inline_code_markup(card, report):
    """Catches malformed backtick-delimited code before it ships — the exact
    class of bug behind a real, live-reported issue ("the code in cards is
    shown like raw text"). Two forms are understood: a SINGLE matched backtick
    pair per inline span, and a well-formed triple-backtick fenced block (its
    own fences, and any bare backtick used as code inside it, are fine). An
    unpaired fence, an unpaired backtick, or a stray run of 2+ backticks
    outside a fenced block renders as literal stray characters, not code."""
    cid = card.get("id")
    for field in INLINE_CODE_CHECKED_FIELDS:
        text = card.get(field) or ""
        if "`" not in text:
            continue
        fences = text.count("```")
        if fences % 2 != 0:
            report.error(
                f'card {cid}: "{field}" has an unpaired ``` fence ({fences} occurrences, '
                "expected an even number) — every opening fence needs a closing one"
            )
            continue
        remainder = FENCED_CODE_BLOCK_RE.sub("", text)
        if "`" not in remainder:
            continue
        if remainder.count("`") % 2 != 0:
            report.error(
                f'card {cid}: "{field}" has an odd number of backtick (`) characters — '
                "inline code needs a matched opening and closing backtick "
                "(`` `like this` ``); an unpaired one renders as a literal stray "
                "character instead of styled code"
            )
        run = CONSECUTIVE_BACKTICKS_RE.search(remainder)
        if run:
            report.error(
                f'card {cid}: "{field}" has {len(run.group())} consecutive backticks outside a '
                "fenced block — use a single-backtick inline span or a complete ```language "
                "fenced block"
            )


# One select_blank blank: "___" or a longer run of underscores, as the app splits the prompt.
BLANK_RE = re.compile(r"_{3,}")

# "Listen: What does X do?" - a leftover authoring label, not a task (see validate_cards).
STRAY_LISTEN_PREFIX_RE = re.compile(r"^\s*listen\s*[:,\-–—]", re.IGNORECASE)

_NON_NEG_INT_RE = re.compile(r"^\d+$")
_ABOVE_OPTION_RE = re.compile(r"\b(?:all|none|both|neither)\s+of\s+the\s+above\b", re.IGNORECASE)
_CODE_SPAN_RE = re.compile(r"`[^`\n]+`")
_PROMPT_HINT_TEXT_RE = re.compile(
    r"\((?:one|two|three|four|five|\d+)\s+(?:word|words|digit|digits|letter|letters|character|characters|item|items)\)"
    r"|\(\s*starts?\s+with\s+[^)]+\)"
    r"|\(\s*(?:acronym|abbreviation|singular|plural|lowercase|uppercase|no spaces|exact name|module name|method name|function name|keyword)\s*\)",
    re.IGNORECASE,
)
_PROMPT_HINT_PARENS_BLANK_RE = re.compile(r"(?<![A-Za-z0-9_])\([A-Za-z0-9_ -]*_{2,}[A-Za-z0-9_ -]*\)")
_ARTICLE_BEFORE_BLANK_RE = re.compile(r"\b(an?)\s+_{3,}", re.IGNORECASE)
_ABSURD_DISTRACTORS = frozenset({
    "magic", "pure luck", "horoscope", "astrology", "aliens", "unicorns", "telepathy", "witchcraft",
    "random guess", "guess randomly", "nothing bad happens", "they are all identical", "all of them are identical",
    "skip tests", "delete everything", "always crashes", "always breaks", "never tested", "the weather",
})
_WEATHER_CONTEXT_RE = re.compile(
    r"\b(?:weather|climate|rain|storm|wind|forecast|temperature|season|meteorolog|atmosphere|sun|snow|cloud)\b",
    re.IGNORECASE,
)


def _needs_an(option):
    """True if option definitely takes 'an', False if it definitely takes 'a', None if ambiguous."""
    cleaned = option.strip().lstrip("`'\"(")
    if not cleaned:
        return None
    first = re.split(r"[\s/-]+", cleaned)[0]
    if not first or not first[0].isalpha():
        return None
    if first.isupper() and 2 <= len(first) <= 5:
        return None
    low = first.lower()
    if low[0] in ("u", "h") or low.startswith(("eu", "one", "once")):
        return None
    return low[0] in "aeio"


def _check_importer_rules(c, ctype, cid, report):
    """Rules the APP enforces at import (plus duplicate/shuffle-breaking option checks),
    so a course that passes here also installs and grades cleanly."""
    raw_options = c.get("options") or ""
    options = _split_options(raw_options) if raw_options.strip() else []
    correct_raw = (c.get("correct_index") or "").strip()

    if ctype in CHOICE_LIST_TYPES:
        if len(options) < 2:
            report.error(f"card {cid}: {ctype} needs at least 2 options, got {len(options)}")
        if any(not o.strip() for o in options):
            report.error(f"card {cid}: {ctype} has an empty option")
        seen = set()
        dups = []
        for o in options:
            key = o.strip()
            if not key:
                continue
            if key in seen:
                dups.append(key)
            seen.add(key)
        if dups:
            report.error(
                f"card {cid}: {ctype} has duplicate option(s): "
                + ", ".join(repr(d) for d in dict.fromkeys(dups))
            )
        for o in options:
            if _ABOVE_OPTION_RE.search(o):
                report.error(
                    f'card {cid}: option "{o.strip()}" references option position and breaks when options are shuffled'
                )
        parts = [p.strip() for p in correct_raw.split("|")] if correct_raw else []
        if ctype == "multi_select":
            if not parts or any(not _NON_NEG_INT_RE.fullmatch(p) for p in parts):
                report.error(f'card {cid}: multi_select has invalid correct_index "{correct_raw}"')
            else:
                idxs = [int(p) for p in parts]
                if any(i < 0 or i >= len(options) for i in idxs):
                    report.error(
                        f'card {cid}: multi_select correct_index "{correct_raw}" is out of range for {len(options)} option(s)'
                    )
                elif len(idxs) != len(set(idxs)):
                    report.error(f'card {cid}: multi_select correct_index "{correct_raw}" contains duplicate index values')
                elif len(idxs) == 1:
                    report.warn(f"card {cid}: multi_select has only 1 correct option — use multiple_choice instead")
        else:
            if len(parts) != 1 or not _NON_NEG_INT_RE.fullmatch(parts[0]):
                report.error(f'card {cid}: {ctype} needs exactly one numeric correct_index, got "{correct_raw}"')
            else:
                idx = int(parts[0])
                if not 0 <= idx < len(options):
                    report.error(
                        f"card {cid}: {ctype} correct_index {idx} is out of range for {len(options)} option(s)"
                    )

    if ctype == "match_pairs":
        pairs = [o for o in options if o.strip()]
        if len(pairs) < 2:
            report.error(f'card {cid}: match_pairs needs at least 2 pairs as "left↔right"')
        lefts = set()
        rights = set()
        for option in pairs:
            if not any(sep in option for sep in ("↔", ":", "/", ",")):
                report.error(
                    f'card {cid}: match_pairs option "{option}" has no separator - write it as "left↔right"'
                )
            elif "↔" in option:
                left_raw, right_raw = option.split("↔", 1)
                left_key = left_raw.strip().lower()
                right_key = right_raw.strip().lower()
                if left_key in lefts:
                    report.error(f'card {cid}: match_pairs has duplicate left side "{left_raw.strip()}"')
                lefts.add(left_key)
                if right_key in rights:
                    report.error(f'card {cid}: match_pairs has duplicate right side "{right_raw.strip()}"')
                rights.add(right_key)
    elif ctype == "true_false":
        first_opt = options[0].strip().lower() if options else ""
        if correct_raw.lower() not in ("true", "false") and first_opt not in ("true", "false"):
            report.error(f'card {cid}: true_false needs correct_index "true" or "false", got "{correct_raw}"')
    elif ctype == "order":
        items = [o.strip() for o in options if o.strip()]
        if len(items) < 2:
            report.error(f"card {cid}: order needs at least 2 items, got {len(items)}")
        seen_items = set()
        dup_items = []
        for item in items:
            if item in seen_items:
                dup_items.append(item)
            seen_items.add(item)
        if dup_items:
            report.error(
                f"card {cid}: order has duplicate item(s): "
                + ", ".join(repr(d) for d in dict.fromkeys(dup_items))
            )
    elif ctype == "reading_passage":
        if len(options) < 3:
            report.error(f"card {cid}: reading_passage needs options[0] as the question plus at least 2 choices")
        elif not _NON_NEG_INT_RE.fullmatch(correct_raw) or not 0 <= int(correct_raw) < len(options) - 1:
            report.error(
                f"card {cid}: reading_passage needs a single numeric correct_index in "
                f'0..{max(0, len(options) - 2)}, got "{correct_raw}"'
            )
    elif ctype == "select_blank" and "___" not in (c.get("prompt") or ""):
        report.error(f'card {cid}: select_blank prompt must contain a "___" blank to fill in')
    elif ctype == "select_blank":
        # The app (selectBlankCard.tsx) treats each run of 3+ underscores as one blank and, when there
        # are several, fills them from the option split on "/", one part per blank; any other split
        # puts the whole option in the first blank and leaves the rest empty (e.g. "I/O/CPU" for two).
        blanks = len(BLANK_RE.findall(c.get("prompt") or ""))
        for option in options if blanks > 1 else []:
            parts = option.split("/")
            if len(parts) != blanks or not all(parts):
                report.error(
                    f'card {cid}: select_blank prompt has {blanks} blanks, so each option needs {blanks} '
                    f'non-empty "/"-separated parts, one per blank - "{option}" has {len(parts)}; '
                    'a part cannot contain "/" itself (reword it, or use one blank)'
                )


def _check_option_tells(c, ctype, cid, report, course_name=""):
    """High-precision warnings for choice-card tells: leftover format hints,
    select_blank a/an elimination, backtick formatting tells, and absurd wrong options."""
    if ctype not in CHOICE_LIST_TYPES or (c.get("role") or "") == "preview":
        return
    raw_options = c.get("options") or ""
    options = _split_options(raw_options) if raw_options.strip() else []
    correct_raw = (c.get("correct_index") or "").strip()
    parts = [p.strip() for p in correct_raw.split("|")] if correct_raw else []
    if not parts or any(not _NON_NEG_INT_RE.fullmatch(p) for p in parts):
        return
    correct_indices = [int(p) for p in parts]
    if any(i < 0 or i >= len(options) for i in correct_indices):
        return
    correct_set = set(correct_indices)
    prompt = (c.get("prompt") or "").strip()

    # 1. Leftover typing-card format hint (ignoring code spans like `Semaphore(___)`
    #    and select_blank's own inline blank such as `(___ parallelism)`)
    plain_prompt = _CODE_SPAN_RE.sub(" ", prompt)
    hint_match = _PROMPT_HINT_TEXT_RE.search(plain_prompt)
    if hint_match is None and ctype != "select_blank":
        hint_match = _PROMPT_HINT_PARENS_BLANK_RE.search(plain_prompt)
    if hint_match:
        report.warn(
            f'card {cid}: prompt contains leftover format hint "{hint_match.group(0)}" '
            "that can eliminate options or contradict them"
        )

    # 2. Single-answer tells: select_blank a/an elimination & backtick formatting tell
    if len(correct_indices) == 1:
        c_idx = correct_indices[0]
        if ctype == "select_blank":
            art_match = _ARTICLE_BEFORE_BLANK_RE.search(prompt)
            if art_match:
                want_an = art_match.group(1).lower() == "an"
                if _needs_an(options[c_idx]) is want_an:
                    bad_art = [
                        o.strip() for i, o in enumerate(options)
                        if i != c_idx and _needs_an(o) is (not want_an)
                    ]
                    if bad_art:
                        report.warn(
                            f'card {cid}: "{art_match.group(0)}" grammatically eliminates wrong option(s): '
                            + ", ".join(repr(b) for b in bad_art)
                        )
        if ctype != "image_choice" and len(options) >= 3:
            c_bt = bool(_CODE_SPAN_RE.search(options[c_idx]))
            w_bts = [bool(_CODE_SPAN_RE.search(o)) for i, o in enumerate(options) if i != c_idx]
            if c_bt and not any(w_bts):
                report.warn(
                    f"card {cid}: only the correct option uses inline-code backticks — "
                    "style options consistently so formatting is not a tell"
                )
            elif not c_bt and all(w_bts):
                report.warn(
                    f"card {cid}: only the wrong options use inline-code backticks — "
                    "style options consistently so formatting is not a tell"
                )

    # 3. Unmistakably absurd throwaway wrong options (never flags marked-correct options)
    absurd = []
    for i, o in enumerate(options):
        if i in correct_set:
            continue
        norm = o.strip().rstrip(".!?").lower()
        if norm in _ABSURD_DISTRACTORS or (
            norm == "weather"
            and course_name != "wilderness-survival"
            and not _WEATHER_CONTEXT_RE.search(prompt)
        ):
            absurd.append(o.strip())
    if absurd:
        report.warn(
            f"card {cid}: wrong option(s) "
            + ", ".join(repr(b) for b in absurd)
            + " read like absurd throwaway fillers — replace with believable distractors"
        )


def validate_cards(units, cards, report, media_files=None):
    """media_files: set of filenames available to reference (image/audio), or
    None to skip the file-existence check (e.g. when validating raw source/
    CSVs where images/media aren't co-located the same way)."""
    unit_ids = set()
    for u in units:
        uid = u.get("id")
        if uid in unit_ids:
            report.error(f'units.csv: duplicate unit id "{uid}"')
        unit_ids.add(uid)

    # A deck whose whole job is reviewing earlier material (a mock/practice
    # exam, a final recap) legitimately re-asks questions verbatim from
    # earlier decks — that's the deck's actual point, not a copy-paste
    # accident. Recognized by title convention rather than a schema field:
    # keeps this working for any course that names its own recap decks this
    # way without a CSV format change. A real example that motivated this:
    # canadian-citizenship's "Practice Exam 1/2/3" decks re-test ~90
    # questions from earlier decks verbatim, by design.
    RECAP_DECK_KEYWORDS = ("practice exam", "practice test", "final review", "recap")
    recap_unit_ids = {
        u.get("id")
        for u in units
        if any(kw in (u.get("title") or "").lower() for kw in RECAP_DECK_KEYWORDS)
    }

    card_ids = set()
    mains_by_id = {}
    exam_cards = []
    exercises = []
    previews = []
    units_with_cards = set()
    prompt_seen_at = {}  # normalized prompt -> first card id that used it
    cards_with_explanation = 0
    for c in cards:
        cid = c.get("id")
        if cid in card_ids:
            report.error(f'cards.csv: duplicate card id "{cid}"')
        card_ids.add(cid)
        units_with_cards.add(c.get("unit_id"))
        if (c.get("explanation") or "").strip():
            cards_with_explanation += 1

        ctype = c.get("type") or "multiple_choice"
        if ctype not in KNOWN_TYPES:
            report.error(f'card {cid}: unknown type "{ctype}"')

        role = c.get("role")
        if role not in ("main", "exercise", "preview", "exam"):
            report.error(
                f'card {cid}: role must be "main", "exercise", "preview", or "exam", got "{role}"'
            )

        _check_inline_code_markup(c, report)
        _check_importer_rules(c, ctype, cid, report)
        _check_option_tells(c, ctype, cid, report, course_name=getattr(report, "label", ""))

        uid = c.get("unit_id")
        if uid not in unit_ids:
            report.error(f'card {cid}: unit_id "{uid}" does not match any row in units.csv')

        prompt = (c.get("prompt") or "").strip()
        if ctype != "listening_card" and STRAY_LISTEN_PREFIX_RE.match(prompt):
            report.error(
                f'card {cid}: prompt starts with a "Listen:" instruction - the learner is not being asked '
                "to listen for anything the question does not already say; drop the prefix (only a "
                "listening_card, whose prompt is the audio itself, is a real listening task)"
            )
        if not prompt and ctype != "listening_card":
            report.error(f"card {cid}: empty prompt")
        elif ctype == "preview_card":
            # preview_card's "prompt" column holds teaching prose (the
            # `concept`), not a quiz question — the atomicity word-count
            # rule below is aimed at prompts a learner must parse under
            # time pressure and doesn't apply here.
            pass
        elif ctype == "reading_passage":
            # reading_passage's "prompt" column holds the passage itself —
            # a longer text, dialogue, or short story — which is deliberately
            # over the atomicity word cap by design, not a sign of a
            # bloated quiz question. The actual comprehension question is
            # options[0] (see the CSV format doc comment near KNOWN_TYPES),
            # which is checked for length below instead.
            options_raw = (c.get("options") or "").strip()
            option_list = _split_options(options_raw)
            question = option_list[0] if option_list else ""
            if _word_count(question) >= MAX_PROMPT_WORDS:
                report.error(
                    f"card {cid}: reading_passage's comprehension question "
                    f"(options[0]) is {_word_count(question)} words — limit is "
                    f"{MAX_PROMPT_WORDS - 1}."
                )
        elif ctype == "cloze_passage":
            # Same reasoning as reading_passage: the passage itself is
            # deliberately long. Unlike reading_passage there's no separate
            # short "question" text to check either — the whole point is
            # blanks in a longer passage — so this is a full exemption, not
            # a check on a different field.
            pass
        elif ctype == "select_blank" and "\n" in prompt:
            # select_blank renders as one inline flow — before-text, the
            # tappable blank, then after-text — so the app's own import
            # validation hard-rejects any embedded newline here (confirmed:
            # a course with a multi-line "Complete: ...\ncode___here" prompt
            # fails to import with "prompt cannot contain a newline — before/
            # blank/after must stay one inline flow"). Unlike the generic
            # newline exemption below (for types that legitimately show a
            # multi-line code/command snippet), select_blank has no such
            # multi-line rendering path, so this must be a hard error, not a
            # pass-through.
            report.error(
                f"card {cid}: select_blank prompt contains a newline — it "
                f"must be a single inline line (before-text ___ after-text), "
                f"e.g. \"t.join(___=5) waits, but gives up after 5 seconds.\""
            )
        elif "\n" in prompt:
            # A prompt with a literal embedded newline is a code/command
            # snippet (e.g. "What does this print?\nx = 1\nprint(x)"), never
            # natural-language prose — no real quiz question is authored
            # with a hard line break. The atomicity word-count rule assumes
            # prose and once miscounted a properly-formatted 4-line snippet
            # as "19 words", which pushed a real course to cram the code
            # into a single semicolon-joined, unindented line just to pass
            # validation — objectively worse code, not a shorter question.
            # Same reasoning as reading_passage/cloze_passage above: this
            # field holds substantial embedded content, not a question to
            # keep atomic.
            pass
        else:
            options_raw = (c.get("options") or "").strip()
            option_list = _split_options(options_raw)
            prompt_words = _word_count(prompt)
            option_word_counts = [_word_count(o) for o in option_list]
            total_words = prompt_words + sum(option_word_counts)

            prompt_ok = prompt_words < MAX_PROMPT_WORDS
            if ctype in CHOICE_LIST_TYPES:
                options_ok = all(w < MAX_OPTION_WORDS or _is_place_name(o) for o, w in zip(option_list, option_word_counts))
            else:
                options_ok = True
            fits_total = total_words <= MAX_TOTAL_WORDS

            if not (prompt_ok and options_ok) and not fits_total:
                if not prompt_ok and ctype in CHOICE_LIST_TYPES and not options_ok:
                    report.error(
                        f"card {cid}: prompt is {prompt_words} words (limit {MAX_PROMPT_WORDS}) "
                        f"and has an option over {MAX_OPTION_WORDS} words — split into more "
                        "cards, or shorten so prompt+options together are "
                        f"{MAX_TOTAL_WORDS} words or fewer"
                    )
                elif not prompt_ok:
                    report.error(
                        f"card {cid}: prompt is {prompt_words} words — limit is "
                        f"{MAX_PROMPT_WORDS - 1}, or {MAX_TOTAL_WORDS} words total "
                        "including options. Split into more cards instead of padding one."
                    )
                else:
                    long_options = [
                        o for o, w in zip(option_list, option_word_counts) if w >= MAX_OPTION_WORDS and not _is_place_name(o)
                    ]
                    report.error(
                        f"card {cid}: option(s) over {MAX_OPTION_WORDS - 1} words: "
                        f"{', '.join(long_options)} — limit is {MAX_OPTION_WORDS - 1} words "
                        f"per option, or {MAX_TOTAL_WORDS} words total including the prompt"
                    )

            # A multiple_choice/multi_select card where EVERY listed option
            # is marked correct has no genuine wrong answer to discriminate
            # against — it can't actually be graded (a multi_select where
            # you must tap everything on screen isn't a real judgment call).
            # That "list all N members, nothing false among them" shape
            # belongs in a preview card (always-correct by design), not a
            # graded main/exercise card. Only applies to types that use
            # options as genuinely parallel choices — see CHOICE_LIST_TYPES.
            if ctype in ("multiple_choice", "multi_select", "media_card") and len(option_list) > 1:
                correct_raw = (c.get("correct_index") or "").strip()
                if correct_raw:
                    try:
                        correct_indices = {int(x) for x in correct_raw.split("|") if x.strip() != ""}
                    except ValueError:
                        correct_indices = set()
                    if correct_indices and correct_indices == set(range(len(option_list))):
                        report.error(
                            f"card {cid}: every option is marked correct (correct_index "
                            f'"{correct_raw}" covers all {len(option_list)} options) — there is '
                            "no genuine wrong answer to grade against. Move this \"list all "
                            "of them\" content into a preview card instead, or add a real "
                            "distractor option."
                        )

            # A soft, deliberately imprecise heuristic for "this prompt is
            # probably testing more than one fact" — true atomicity can't be
            # mechanically verified, so this nudges rather than blocks.
            # More than one "?" is the cheapest, least-false-positive-prone
            # signal available without actually understanding the content —
            # a prompt like "Match each term and its definition" (legitimate
            # for match_pairs) would false-positive on an "and"-based check,
            # so that idea was deliberately not implemented.
            if prompt.count("?") > 1:
                report.warn(f'card {cid}: prompt has more than one "?" — likely testing more than one fact, consider splitting into separate cards')

            # Exact-duplicate-after-normalizing catches accidental copy-paste
            # cards (a real, easy mistake with a scratch script appending
            # rows) — deliberately not fuzzy-matched, since near-duplicates
            # are often legitimate (e.g. the same statement asked true vs.
            # false in two different true_false cards). Keys on prompt +
            # options together, not prompt alone: several card types
            # (command_output's "What does this print?", code_fill's
            # "Complete the ___") legitimately reuse the exact same short
            # prompt across many cards whose real content lives in
            # `options` — comparing prompt alone flagged dozens of false
            # positives on real courses before this was caught.
            # listening_card is exempt here too, same
            # reasoning as the in-pack identical-question check above:
            # repeating a listening prompt verbatim across
            # unrelated cards is genuine, intentional spaced repetition of
            # the same phrase, not a copy-paste accident. A card living in a
            # recap/practice-exam deck (see RECAP_DECK_KEYWORDS above) is
            # exempt from being flagged as the LATER duplicate — reusing an
            # earlier deck's question there is the deck's whole point —
            # but still gets RECORDED into prompt_seen_at like any other
            # card, so a genuine accidental duplicate within the recap deck
            # itself (or a later real duplicate of ITS wording) still gets
            # caught.
            if ctype != "listening_card":
                normalized = " ".join(prompt.lower().split()) + "||" + (c.get("options") or "").strip().lower()
                if normalized in prompt_seen_at and uid not in recap_unit_ids:
                    report.warn(
                        f'card {cid}: prompt+options are a near-exact duplicate of card {prompt_seen_at[normalized]}'
                    )
                if normalized not in prompt_seen_at:
                    prompt_seen_at[normalized] = cid

        if c.get("audio") and ctype not in ("media_card", "listening_card"):
            report.error(
                f'card {cid}: "audio" is set but type is "{ctype}" — audio only works on '
                "media_card or listening_card"
            )
        # "audio" is optional on listening_card — with none, the app speaks
        # the correct answer live via the device's own TTS instead (see the
        # app's listeningCard.tsx's listeningContentSchema doc comment). A
        # real recording is still preferred when one exists, so this is a
        # warning, not a hard error.
        if ctype == "listening_card" and not c.get("audio"):
            report.warn(
                f'card {cid}: listening_card has no "audio" — it will fall back to live '
                "on-device TTS instead of a real recording"
            )

        if role == "main":
            # A main card is the one graded encounter that actually schedules
            # spaced repetition — true_false is a 50/50 guess, which lets a
            # learner "pass" it without knowing the material. Reserve
            # true_false for practice/exercise cards, where a guessable
            # answer is lower-stakes reinforcement, not the real test.
            if ctype == "true_false":
                report.error(
                    f'main card {cid}: type is "true_false" — a main card must not be '
                    "true_false (a 50/50 guess undermines grading it); use a different type "
                    "and reserve true_false for practice cards"
                )
            mains_by_id[cid] = c
        elif role == "exercise":
            if not (c.get("related_main_id") or "").strip():
                report.error(f"card {cid}: exercise card has no related_main_id")
            exercises.append(c)
        elif role == "preview":
            if not (c.get("related_main_id") or "").strip():
                report.error(f"card {cid}: preview card has no related_main_id")
            previews.append(c)
        elif role == "exam":
            # Exam-only question: never in a lesson or in spaced repetition, so no linked main card,
            # and only the types a course exam is built from.
            if ctype not in ("multiple_choice", "true_false"):
                report.error(f'exam card {cid}: type must be multiple_choice or true_false, got "{ctype}"')
            if (c.get("related_main_id") or "").strip():
                report.error(f"card {cid}: exam card must not have a related_main_id")
            exam_cards.append(c)

        if media_files is not None:
            for col in ("image", "audio"):
                fn = c.get(col)
                if fn and fn not in media_files:
                    report.error(f'card {cid}: {col} "{fn}" is not in the archive')

    # Exam bank size: about one exam question per two main cards, and at least 40, so the course
    # can offer several different numbered exams (20 questions each).
    wanted = max(40, len(mains_by_id) // 2)
    if not exam_cards:
        report.warn(f"no exam cards (role \"exam\") - write at least {wanted} so \"Test yourself\" has a real question bank")
    elif len(exam_cards) < wanted:
        report.warn(f"only {len(exam_cards)} exam cards - aim for at least {wanted} (1 per 2 main cards, minimum 40)")

    # Cross-reference exercises -> mains, and count coverage.
    exercise_count_by_main = {}
    exercise_types_by_main = {}
    for e in exercises:
        rid = e.get("related_main_id")
        if rid and rid not in mains_by_id:
            report.error(
                f'card {e.get("id")}: related_main_id "{rid}" does not point to a main card'
            )
        else:
            exercise_count_by_main[rid] = exercise_count_by_main.get(rid, 0) + 1
            exercise_types_by_main.setdefault(rid, set()).add(e.get("type") or "multiple_choice")

    previews_by_main = {}
    for p in previews:
        rid = p.get("related_main_id")
        if rid and rid not in mains_by_id:
            report.error(
                f'card {p.get("id")}: related_main_id "{rid}" does not point to a main card'
            )
        elif rid:
            previews_by_main.setdefault(rid, []).append(p.get("id"))

    for mid in mains_by_id:
        n = exercise_count_by_main.get(mid, 0)
        # Strict per-pack rule: every main card needs a paired preview card
        # and at least 2 practice cards (see the "pack" requirements in
        # docs/CARD_AUTHORING.md) — this is a hard error, not a guideline.
        if mid not in previews_by_main:
            report.error(f"main card {mid} has no preview card — every pack needs exactly one")
        elif len(previews_by_main[mid]) > 1:
            report.error(
                f"main card {mid} has {len(previews_by_main[mid])} preview cards "
                f"({', '.join(previews_by_main[mid])}) — a pack needs exactly one"
            )
        if n < 2:
            report.error(f"main card {mid} has only {n} practice card(s) — a pack needs at least 2")
        # A soft variety nudge, not an error — 5+ practice cards all sharing
        # one type usually means a card type was picked out of habit rather
        # than fit; occasionally a topic genuinely only fits one type well,
        # so this warns rather than blocks.
        if n >= 5 and len(exercise_types_by_main.get(mid, set())) == 1:
            only_type = next(iter(exercise_types_by_main[mid]))
            report.warn(
                f'main card {mid}: all {n} practice cards are "{only_type}" — '
                "consider mixing in another type for variety"
            )

        # A pack's practice cards are supposed to "attack the same concept
        # from a different angle" (see AUTHORING.md) — asking the literal
        # identical question twice with only the wrong-answer set changed
        # (e.g. "Hello یعنی چی؟" three times, each with different
        # distractors) isn't a different angle, it's the same test with
        # cosmetic variation. Repetition of a listening prompt
        # (listening_card — genuinely re-hearing the same phrase) is
        # fine and excluded here, as are
        # reading_passage and cloze_passage: their "prompt" is the shared
        # passage text itself — several genuinely different comprehension
        # questions (or different blank sets) about the same passage are
        # supposed to repeat it (what actually varies lives in options, not
        # prompt). The preview
        # card is part of this same scope too — a preview that's a verbatim
        # copy of its own main card (same type, same prompt) isn't a
        # preview at all, just the same question asked twice in a row.
        pack_ids = (
            {mid}
            | {e.get("id") for e in exercises if e.get("related_main_id") == mid}
            | set(previews_by_main.get(mid, []))
        )
        prompt_type_counts = {}
        for c in cards:
            if c.get("id") not in pack_ids:
                continue
            ctype = c.get("type") or "multiple_choice"
            if ctype in ("listening_card", "reading_passage", "cloze_passage"):
                continue
            prompt = (c.get("prompt") or "").strip()
            if not prompt:
                continue
            key = (ctype, prompt)
            prompt_type_counts[key] = prompt_type_counts.get(key, 0) + 1
        for (ctype, prompt), count in prompt_type_counts.items():
            if count > 1:
                report.error(
                    f'main card {mid}: {count} cards ask the identical "{ctype}" question '
                    f'"{prompt}" — vary the question itself, not just the wrong answers, '
                    "or use a different card type for that practice angle"
                )

    # Course-wide type variety: catches a whole course leaning on 1-2 types
    # out of the 16 available, which the per-deck check above can miss if
    # each individual deck looks varied but the course as a whole doesn't.
    all_types_used = {c.get("type") or "multiple_choice" for c in cards}
    if len(cards) >= 20 and len(all_types_used) < 5:
        report.warn(
            f"this course only uses {len(all_types_used)} card type(s) "
            f"({', '.join(sorted(all_types_used))}) across {len(cards)} cards — "
            f"{len(KNOWN_TYPES)} types are available; consider mixing in more for variety"
        )

    # Type BALANCE, distinct from type COUNT above: a course can use 8 of
    # the 16 types and still have 80% of its cards be multiple_choice — the
    # check above wouldn't catch that. preview_card is excluded here since
    # its count is structurally fixed (one per pack, not a stylistic
    # choice), which would otherwise mechanically distort the "share"
    # figure for every course. Threshold is deliberately loose (55%, not an
    # even 1/N split) — some skew toward the most learner-friendly types
    # (multiple_choice, true_false) is normal and fine; this only flags a
    # genuine over-reliance on one format.
    MAX_SINGLE_TYPE_SHARE = 0.55
    gradeable_cards = [c for c in cards if (c.get("type") or "multiple_choice") != "preview_card"]
    if len(gradeable_cards) >= 20:
        type_counts = {}
        for c in gradeable_cards:
            t = c.get("type") or "multiple_choice"
            type_counts[t] = type_counts.get(t, 0) + 1
        dominant_type, dominant_count = max(type_counts.items(), key=lambda kv: kv[1])
        dominant_share = dominant_count / len(gradeable_cards)
        if dominant_share > MAX_SINGLE_TYPE_SHARE:
            report.warn(
                f'"{dominant_type}" makes up {dominant_count}/{len(gradeable_cards)} '
                f"({round(100 * dominant_share)}%) of this course's gradeable cards — "
                f"consider rebalancing so no single type is over {round(100 * MAX_SINGLE_TYPE_SHARE)}%"
            )

    # Two course-wide "is the correct answer guessable from a tell, not the
    # content" checks, for the choice-list types whose options are genuinely
    # parallel (see CHOICE_LIST_TYPES). The app shuffles display order fresh
    # every time a card is shown (src/lib/shuffle.ts) — random per showing,
    # not a fixed per-card seed — specifically so a learner can't memorize
    # "the correct one is always first/last". These checks catch the two
    # tells that survive shuffling: (1) the correct option is *authorably*
    # the longest one unusually often (length correlates with correctness
    # regardless of display order — a longer, more "complete-sounding"
    # option reads as more likely correct even shuffled), and (2) the
    # correct option is *authored* at a suspiciously non-random index —
    # this doesn't leak to a shuffling learner, but it hurts anyone who
    # reads raw cards.csv (a reviewer, or a card type that doesn't shuffle
    # yet) and makes a lopsided ledger easy to spot-fix at the source.
    MAX_LONGEST_CORRECT_SHARE = 0.40
    MIN_SAMPLE_FOR_BALANCE_CHECK = 15
    longest_correct = 0
    first_correct = 0
    balance_sample = 0
    for c in cards:
        ctype = c.get("type") or "multiple_choice"
        if ctype not in CHOICE_LIST_TYPES:
            continue
        options_raw = (c.get("options") or "").strip()
        option_list = _split_options(options_raw)
        correct_raw = (c.get("correct_index") or "").strip()
        if len(option_list) < 3 or not correct_raw:
            continue
        try:
            correct_index = int(correct_raw.split("|", 1)[0])
        except ValueError:
            continue
        if not 0 <= correct_index < len(option_list):
            continue
        balance_sample += 1
        lengths = [len(o) for o in option_list]
        if lengths[correct_index] == max(lengths) and lengths.count(max(lengths)) == 1:
            longest_correct += 1
        if correct_index == 0:
            first_correct += 1
    if balance_sample >= MIN_SAMPLE_FOR_BALANCE_CHECK:
        longest_share = longest_correct / balance_sample
        if longest_share > MAX_LONGEST_CORRECT_SHARE:
            report.warn(
                f"the correct option is the single longest one in {longest_correct}/"
                f"{balance_sample} ({round(100 * longest_share)}%) of this course's choice-list "
                f"cards — a learner can guess from length alone above chance "
                f"(~{round(100 / 3.5)}% expected for 3-4 options); write distractors closer "
                "in length to the correct option"
            )
        # An even authored spread across 4 positions is 25% each; this only
        # flags a real skew, not "not exactly 25%" — most existing courses
        # sit near 100% (correct_index always 0), which is exactly what
        # this is meant to catch.
        first_share = first_correct / balance_sample
        if first_share > 0.40:
            report.warn(
                f"correct_index is 0 (the first option) in {first_correct}/{balance_sample} "
                f"({round(100 * first_share)}%) of this course's choice-list cards — vary "
                "which position the correct answer is authored at (display order is "
                "shuffled at runtime, but a skewed source ledger is still worth fixing, "
                "and any card type that doesn't shuffle depends on this directly)"
            )

    # Typing (type_answer, numeric_answer, code_fill, command_output,
    # short_answer) is slower and more error-prone to grade than tapping —
    # capped at 10% of a course's cards so review stays quick (see
    # AUTHORING.md's "typing budget" section).
    if cards:
        def _requires_typing(c):
            card_type = c.get("type") or "multiple_choice"
            if card_type in TYPING_TYPES:
                return True
            # listening_card only requires typing for its own
            # response_type: "type" variant (not "select"/"order") — see
            # this file's KNOWN_TYPES doc comment and the app's own
            # src/domain/cardTypeMix.ts, which makes the identical
            # content-aware distinction.
            if card_type == "listening_card":
                response_type = (c.get("options") or "").split("|", 1)[0].strip()
                return response_type == "type"
            return False

        typing_count = sum(1 for c in cards if _requires_typing(c))
        typing_ratio = typing_count / len(cards)
        if typing_ratio > MAX_TYPING_CARD_RATIO:
            report.warn(
                f"{typing_count}/{len(cards)} cards ({round(100 * typing_ratio)}%) require typing — "
                f"consider trimming below {round(100 * MAX_TYPING_CARD_RATIO)}% so review stays quick to tap through"
            )

    # Audio only ever lives on media_card (see AUTHORING.md's "Audio"
    # section) — a course introducing real terminology with zero media_card
    # cards means nothing in it has ever been narrated. This can't detect
    # "does every technical term specifically have audio" (that needs a
    # human judgment call on what counts as a new term), but a total-zero
    # count is a reliable, cheap signal that audio was skipped entirely.
    if len(cards) >= 20 and not any(
        (c.get("type") or "") in ("media_card", "listening_card") for c in cards
    ):
        report.warn(
            "no media_card or listening_card cards found in this course — nothing in it "
            "has any real recorded audio (a teachesLanguage course's own auto-played TTS "
            "doesn't count as authored narration)"
        )

    # An orphaned deck (no card at all references it) usually means a deck
    # was added to units.csv and then forgotten during card-writing, not a
    # deliberate empty deck — empty decks aren't a real use case here.
    for u in units:
        uid = u.get("id")
        if uid not in units_with_cards:
            report.warn(f'unit {uid} ("{u.get("title")}"): has no cards at all')
        if not (u.get("image") or "").strip():
            report.error(f'unit {uid} ("{u.get("title")}"): has no "image" set — every deck needs one')

    # Explanations are optional per-card, but a course where almost none of
    # its cards have one is a course that never uses the one place a wrong
    # answer gets a chance to actually teach something. An aggregate warning
    # (not one per card) — with explanations this rare across every existing
    # course, a per-card version would be pure noise, not a useful nudge.
    if len(cards) >= 20 and cards_with_explanation / len(cards) < 0.15:
        pct = round(100 * cards_with_explanation / len(cards))
        report.warn(
            f"only {cards_with_explanation}/{len(cards)} cards ({pct}%) have an explanation — "
            "consider adding one wherever a wrong answer wouldn't be obvious why it's wrong"
        )

    if media_files is not None:
        for u in units:
            for col in ("image", "section_image"):
                fn = u.get(col)
                if fn and fn not in media_files:
                    report.error(f'unit {u.get("id")}: {col} "{fn}" is not in the archive')


def validate_zip(course_dir, meta, report):
    # Validates the actual committed <slug>.zip or <slug>.yaaddi every course ships
    if not meta or not meta.get("file"):
        return
    zip_path = os.path.join(course_dir, meta["file"])
    if not (zip_path.endswith(".zip") or zip_path.endswith(".yaaddi")) or not os.path.isfile(zip_path):
        return  # already reported missing by validate_meta_json — nothing more to check here

    try:
        with open(zip_path, "rb") as zfh:
            raw_bytes = zfh.read()
        if zip_path.endswith(".yaaddi") and raw_bytes.startswith(b"YADI") and len(raw_bytes) >= 6:
            raw_bytes = raw_bytes[6:]
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            names = zf.namelist()
            # Both the bare basename (flat files like "unit1.png") and the
            # full in-zip path (subfolder-qualified refs like
            # "cards/card_12.png", matching the raw CSV value exactly, per
            # csvZipImport.ts's own root-then-images/-then-media/ lookup)
            # need to be recognized as "in the archive".
            media_files = {os.path.basename(n) for n in names} | set(names)

            def read(fn):
                candidates = [n for n in names if os.path.basename(n) == fn]
                if not candidates:
                    return None
                return zf.read(candidates[0]).decode("utf-8-sig")

            units_text = read("units.csv")
            cards_text = read("cards.csv")
            if units_text is None:
                report.error("units.csv not found inside the zip")
            if cards_text is None:
                report.error("cards.csv not found inside the zip")
            if units_text is not None and cards_text is not None:
                units = read_csv_text(units_text)
                cards = read_csv_text(cards_text)
                report.info(f"{len(units)} units, {len(cards)} cards")
                validate_cards(units, cards, report, media_files=media_files)

            glossary_text = read("glossary.csv")
            card_ids = {c.get("id") for c in cards} if cards_text is not None else None
            if glossary_text is None:
                # Required for every course (see validate_glossary's doc
                # comment) — checked here too since a plain `validate_course.py
                # <course>` run (no --source) only looks at the built zip.
                report.error(
                    "glossary.csv not found inside the zip — every course must "
                    "ship one (see flashcard-course-creator SKILL.md §2a)"
                )
            else:
                zip_anchors = {}
                for entry in zf.namelist():
                    if entry.startswith("articles/") and entry.endswith(".md"):
                        body = zf.read(entry).decode("utf-8-sig")
                        zip_anchors[entry[len("articles/"):-3]] = set(ANCHOR_IN_ARTICLE.findall(body))
                validate_glossary_rows(read_csv_text(glossary_text), report, card_ids, zip_anchors, media_files)
    except zipfile.BadZipFile:
        report.error(f'"{meta["file"]}" is not a valid zip file')


def validate_yaaddi_file(course_dir, meta, report):
    if not meta or not isinstance(meta.get("yaaddiFile"), str) or not meta["yaaddiFile"]:
        return
    yaaddi_path = os.path.join(course_dir, meta["yaaddiFile"])
    if not os.path.isfile(yaaddi_path):
        return
    with open(yaaddi_path, "rb") as f:
        data = f.read()
    if not data.startswith(b"YADI\x01\x01"):
        report.error(f'"{meta["yaaddiFile"]}" is missing the YADI v1 course header')
        return
    import io
    try:
        with zipfile.ZipFile(io.BytesIO(data[6:])) as zf:
            names = set(zf.namelist())
            for req in ("meta.csv", "units.csv", "cards.csv", "glossary.csv"):
                if req not in names:
                    report.error(f'"{meta["yaaddiFile"]}" is missing {req}')
    except zipfile.BadZipFile:
        report.error(f'"{meta["yaaddiFile"]}" does not contain a valid zip payload')


def validate_glossary(source_dir, report, cards=None):
    """Checks source/glossary.csv — see docs/GLOSSARY.md in the app repo for
    the feature this feeds (tap-to-define technical terms, one shared
    definition per term instead of duplicating it into every card).
    Required for every course, no exceptions (owner's rule, 2026-09-21,
    flashcard-course-creator SKILL.md §2a) — a course judged to have no real
    jargon still lists its core taught concepts/terms. `cards` (from the
    same source/cards.csv already loaded by the caller) lets
    introduced_by_card_id be checked against real card ids."""
    glossary_path = os.path.join(source_dir, "glossary.csv")
    if not os.path.isfile(glossary_path):
        report.error(
            "source/glossary.csv is missing — every course must ship one "
            "(term,definition,link — one entry per taught concept/term; see "
            "flashcard-course-creator SKILL.md §2a)"
        )
        return
    with open(glossary_path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        report.error("source/glossary.csv exists but has no rows — add at least one term")
    card_ids = {c.get("id") for c in cards} if cards is not None else None
    images_dir = os.path.join(source_dir, "images")
    available = {os.path.relpath(os.path.join(d, f), images_dir).replace(os.sep, "/") for d, _, fs in os.walk(images_dir) for f in fs}
    validate_glossary_rows(
        rows, report, card_ids, read_article_anchors(os.path.join(source_dir, "articles")), available
    )


ARTICLE_REF = re.compile(r"^[a-z0-9][a-z0-9-]*(#[a-z0-9][a-z0-9-]*)?$")
ANCHOR_IN_ARTICLE = re.compile(r"\{#([a-z0-9-]+)\}")


def read_article_anchors(articles_dir):
    """slug -> set of {#anchor} names, for every source/articles/<slug>.md."""
    anchors = {}
    if articles_dir and os.path.isdir(articles_dir):
        for name in sorted(os.listdir(articles_dir)):
            if name.endswith(".md"):
                with open(os.path.join(articles_dir, name), encoding="utf-8-sig") as f:
                    anchors[name[:-3]] = set(ANCHOR_IN_ARTICLE.findall(f.read()))
    return anchors


def validate_article_ref(row_no, term, reference, anchors, report):
    """A glossary row's optional `article` ("slug" or "slug#anchor") must name a real article and heading."""
    if not reference:
        return
    if not ARTICLE_REF.match(reference):
        report.error(
            f'glossary.csv row {row_no} ("{term}"): article "{reference}" must look like "slug" or "slug#anchor" '
            "(lowercase letters, digits and hyphens)"
        )
        return
    if anchors is None:
        return
    slug, _, anchor = reference.partition("#")
    if slug not in anchors:
        report.error(f'glossary.csv row {row_no} ("{term}"): article "{slug}" has no source/articles/{slug}.md')
    elif anchor and anchor not in anchors[slug]:
        report.error(
            f'glossary.csv row {row_no} ("{term}"): articles/{slug}.md has no heading with {{#{anchor}}}'
        )


def validate_glossary_rows(rows, report, card_ids=None, article_anchors=None, media_files=None):
    seen_terms = {}
    for i, row in enumerate(rows, start=1):
        term = (row.get("term") or "").strip()
        definition = (row.get("definition") or "").strip()
        link = (row.get("link") or "").strip()
        validate_article_ref(i, term, (row.get("article") or "").strip(), article_anchors, report)
        image = (row.get("image") or "").strip()
        if image and media_files is not None and image not in media_files:
            report.error(f'glossary.csv row {i} ("{term}"): image "{image}" is not in the course images')
        # Which card actually teaches this term, in teaching order — powers
        # tools/check_key_term_usage.py's forward-reference check (does any
        # EARLIER card use the term before this one introduces it). No
        # structural way to infer this automatically (glossary.csv has never
        # linked to a specific card, unlike language-course vocabulary's
        # main-card ledger) — a human/reviewer judgment call, filled in once
        # per term. Warning, not error, until a review pass has back-filled
        # every existing course's glossary — see docs/TASKS.md for rollout.
        intro_id = (row.get("introduced_by_card_id") or "").strip()
        if term:
            if not intro_id:
                report.warn(
                    f'glossary.csv row {i} ("{term}"): no "introduced_by_card_id" set — '
                    "tools/check_key_term_usage.py can't verify this term isn't used "
                    "before it's taught until this is filled in with the id of the card "
                    "that actually introduces it"
                )
            elif card_ids is not None and intro_id not in card_ids:
                report.error(
                    f'glossary.csv row {i} ("{term}"): introduced_by_card_id "{intro_id}" '
                    "does not match any card in cards.csv"
                )
        if not term:
            report.error(f"glossary.csv row {i}: \"term\" is required.")
            continue
        if not definition:
            report.error(f'glossary.csv row {i} ("{term}"): "definition" is required.')
        key = term.lower()
        if key in seen_terms:
            report.error(
                f'glossary.csv row {i}: term "{term}" is a duplicate of row '
                f"{seen_terms[key]} — every term should appear once."
            )
        else:
            seen_terms[key] = i
        if link and not (link.startswith("http://") or link.startswith("https://")):
            report.warn(
                f'glossary.csv row {i} ("{term}"): "link" doesn\'t look like a URL '
                f'("{link}") — should be a full http(s):// address or left blank.'
            )
        # A learner reads the definition standalone, same self-containment
        # bar as a card — a definition that's just the term restated with a
        # capital letter isn't actually explaining anything.
        if definition and definition.rstrip(".").lower() == term.lower():
            report.warn(
                f'glossary.csv row {i} ("{term}"): definition just restates the term '
                "— write a real explanation."
            )


def validate_deck_images(units, images_dir, report, media_dir=None):
    """Every deck needs its own cover: two decks must not share an image file or identical picture bytes.
    Decks whose image file is missing are reported by the other image checks, not here."""
    import hashlib

    seen = {}
    for u in units:
        name = (u.get("image") or "").strip()
        paths = [os.path.join(d, name) for d in (images_dir, media_dir) if d and name]
        path = next((p for p in paths if os.path.isfile(p)), "")
        if not path:
            continue
        with open(path, "rb") as fh:
            key = hashlib.sha256(fh.read()).hexdigest()
        if key in seen:
            report.error(
                f'decks "{seen[key]}" and "{u.get("title")}" use the same image ({name}) - '
                "give every deck its own cover so learners can tell them apart"
            )
        else:
            seen[key] = u.get("title")


def validate_source(course_dir, report, meta=None):
    """Validates course-drafts/<name>/source/{units,cards}.csv directly, if present —
    lets you check your working CSVs before rebuilding the zip."""
    source_dir = os.path.join(course_dir, "source")
    units_path = os.path.join(source_dir, "units.csv")
    cards_path = os.path.join(source_dir, "cards.csv")
    if not os.path.isfile(units_path) or not os.path.isfile(cards_path):
        return
    with open(units_path, encoding="utf-8-sig") as f:
        units = list(csv.DictReader(f))
    with open(cards_path, encoding="utf-8-sig") as f:
        cards = list(csv.DictReader(f))

    images_dir = os.path.join(source_dir, "images")
    media_dir = os.path.join(source_dir, "media")
    available = set()
    for d in (images_dir, media_dir):
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            rel_root = os.path.relpath(root, d)
            for fn in files:
                available.add(fn)
                if rel_root != ".":
                    # e.g. "cards/card_12.png" for a file organized in a
                    # subfolder (card-level images live under images/cards/
                    # to stay separate from deck-level images/unit*.png) —
                    # a bare os.listdir() only saw the top-level "cards"
                    # directory name, never the files inside it.
                    available.add((rel_root + "/" + fn).replace(os.sep, "/"))
                # "cover" images (course-cover.png etc.) are the source copy
                # behind meta.json's own "image" field, checked separately
                # above against MAX_COVER_DIMENSION — they intentionally
                # aren't square and would false-positive here.
                if d is images_dir and "cover" not in fn.lower():
                    _check_image_size(
                        os.path.join(root, fn),
                        f"source/images/{os.path.relpath(os.path.join(root, fn), images_dir).replace(os.sep, '/')}",
                        report,
                        max_width=MAX_IMAGE_DIMENSION if fn.lower().startswith("unit") else MAX_CARD_IMAGE_DIMENSION,
                    )

    validate_deck_images(units, images_dir, report, media_dir)

    validate_cards(units, cards, report, media_files=available)

    validate_glossary(source_dir, report, cards)

    _validate_meta_csv_color(source_dir, report)
    _validate_meta_csv_exam(source_dir, report)

    # meta.json's optional "toc" is hand-copied from units.csv's title column
    # (see README.md) — nothing keeps them in sync automatically, so this is
    # the one place that catches a course whose deck list changed without
    # its preview being updated to match.
    if meta and meta.get("toc") is not None:
        actual_titles = [u.get("title", "") for u in units]
        if meta["toc"] != actual_titles:
            report.warn(
                f'meta.json "toc" ({len(meta["toc"])} entries) does not match '
                f'source/units.csv\'s title column ({len(actual_titles)} entries) — '
                "the Course Library preview may be stale"
            )


def validate_course_folder(course_dir, check_source=False):
    name = os.path.basename(os.path.normpath(course_dir))
    report = Report(name)
    meta = validate_meta_json(course_dir, report)
    validate_zip(course_dir, meta, report)
    validate_yaaddi_file(course_dir, meta, report)
    if check_source:
        validate_source(course_dir, report, meta=meta)
    return report, meta


def check_id_uniqueness(reports_and_metas):
    """Cross-course check, only meaningful with --all: two courses sharing
    an "id" would make lib/courseUpdates.ts's rename-fallback lookup
    ambiguous (which course does the id actually belong to?) — this is a
    hard error, not a warning, since it silently breaks update-checking for
    both courses in a way an author is unlikely to notice on their own."""
    seen = {}
    for report, meta in reports_and_metas:
        course_id = ((meta or {}).get("id") or "").strip()
        if not course_id:
            continue
        if course_id in seen:
            report.error(f'meta.json "id" ("{course_id}") is also used by "{seen[course_id]}" — ids must be unique across the repo')
        else:
            seen[course_id] = report.label


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("course", nargs="?", help="path to a single course folder")
    parser.add_argument("--all", action="store_true", help="validate every course folder at the repo root")
    parser.add_argument("--source", action="store_true", help="also validate source/*.csv directly, not just the built zip")
    args = parser.parse_args()

    repo_root = os.path.dirname(os.path.abspath(__file__))
    results = []

    if args.all:
        for entry in sorted(os.listdir(repo_root)):
            full = os.path.join(repo_root, entry)
            if os.path.isdir(full) and os.path.isfile(os.path.join(full, "meta.json")):
                results.append(validate_course_folder(full, check_source=args.source))
        check_id_uniqueness(results)
    elif args.course:
        results.append(validate_course_folder(args.course, check_source=args.source))
    else:
        parser.print_help()
        sys.exit(1)

    reports = [r for r, _meta in results]
    for r in reports:
        r.print()

    failed = [r for r in reports if not r.ok()]
    print(f"\n{len(reports)} course(s) checked, {len(failed)} failed.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
