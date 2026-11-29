#!/usr/bin/env python3
"""
Zips one course's source/{meta,units,cards}.csv (+ any referenced images/
audio) into <slug>.zip at the course folder's own root — this IS the file
the app downloads, so it gets committed to the repo tree alongside
meta.json, not left as a build artifact.

Why committed, not a GitHub Release asset: a GitHub Release asset would
avoid the git-history cost of a multi-MB binary, but Release assets
(objects.githubusercontent.com / release-assets.githubusercontent.com,
whichever the download redirect lands on) don't send
Access-Control-Allow-Origin — a browser fetch() from the Yaaddi web app
fails there with a CORS error every time (confirmed against the real repo,
not just docs). raw.githubusercontent.com — what a co-located, committed
file is served from — does support CORS. There's no backend to route
around that gap, so the committed file is the only option that works on
every platform (web included) without standing up server infrastructure.

No dependencies beyond the standard library (same convention as
validate_course.py) — this repo works standalone, without the Yaaddi app
repo cloned alongside.

Usage:
    python build_course_zip.py <course-folder>

Run this after any change to a course's source/, then `git add
<course-folder>/<slug>.zip` before committing — see README.md's
"Adding a new course" / "Updating an existing course" sections.
"""

import configparser
import csv
import io
import json
import os
import re
import sys
import zipfile

YAADDI_COURSE_HEADER = b"YADI\x01\x01"


def read_csv_text(text):
    return list(csv.DictReader(io.StringIO(text)))


def find_media_file(source_dir, filename):
    for candidate in (
        os.path.join(source_dir, filename),
        os.path.join(source_dir, "images", filename),
        os.path.join(source_dir, "media", filename),
    ):
        if os.path.isfile(candidate):
            return candidate
    return None


def collect_referenced_filenames(meta_rows, unit_rows, card_rows, pronunciation_rows=()):
    names = set()
    for row in meta_rows:
        if (row.get("image") or "").strip():
            names.add(row["image"].strip())
    for row in unit_rows:
        if (row.get("image") or "").strip():
            names.add(row["image"].strip())
        if (row.get("section_image") or "").strip():
            names.add(row["section_image"].strip())
    for row in card_rows:
        for col in ("image", "audio", "video"):
            value = (row.get(col) or "").strip()
            if value:
                names.add(value)
    for row in pronunciation_rows:
        if (row.get("audio") or "").strip():
            names.add(row["audio"].strip())
    return sorted(names)


def detect_source_metadata(course_dir):
    meta_json_path = os.path.join(course_dir, "meta.json")
    course_id = None
    if os.path.isfile(meta_json_path):
        try:
            with open(meta_json_path, encoding="utf-8") as f:
                course_id = (json.load(f).get("id") or "").strip() or None
        except Exception:
            course_id = None
    repo = None
    branch = "main"
    git_config = os.path.join(course_dir, ".git", "config")
    if os.path.isfile(git_config):
        try:
            cp = configparser.ConfigParser()
            cp.read(git_config, encoding="utf-8")
            url = cp.get('remote "origin"', "url", fallback="").strip()
            m = re.search(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?$", url)
            if m:
                repo = m.group(1)
        except Exception:
            repo = None
    if not repo:
        return None
    payload = {"repo": repo, "branch": branch}
    if course_id:
        payload["id"] = course_id
    return json.dumps(payload, indent=2) + "\n"


def main():
    if len(sys.argv) != 2:
        print("Usage: python build_release_zip.py <course-folder>", file=sys.stderr)
        sys.exit(1)

    course_dir = sys.argv[1]
    source_dir = os.path.join(course_dir, "source")
    meta_path = os.path.join(source_dir, "meta.csv")
    units_path = os.path.join(source_dir, "units.csv")
    cards_path = os.path.join(source_dir, "cards.csv")

    for path in (meta_path, units_path, cards_path):
        if not os.path.isfile(path):
            print(f"Missing required file: {path}", file=sys.stderr)
            sys.exit(1)

    with open(meta_path, encoding="utf-8-sig") as f:
        meta_text = f.read()
    with open(units_path, encoding="utf-8-sig") as f:
        units_text = f.read()
    with open(cards_path, encoding="utf-8-sig") as f:
        cards_text = f.read()

    glossary_path = os.path.join(source_dir, "glossary.csv")
    glossary_text = None
    if os.path.isfile(glossary_path):
        with open(glossary_path, encoding="utf-8-sig") as f:
            glossary_text = f.read()

    pronunciations_path = os.path.join(source_dir, "pronunciations.csv")
    pronunciations_text = None
    if os.path.isfile(pronunciations_path):
        with open(pronunciations_path, encoding="utf-8-sig") as f:
            pronunciations_text = f.read()

    # "Learn more" articles (optional): source/articles/<slug>.md ship inside the zip as articles/<slug>.md.
    articles_dir = os.path.join(source_dir, "articles")
    articles = {}
    if os.path.isdir(articles_dir):
        for name in sorted(os.listdir(articles_dir)):
            if name.endswith(".md"):
                with open(os.path.join(articles_dir, name), encoding="utf-8-sig") as f:
                    articles[name] = f.read()

    meta_rows = read_csv_text(meta_text)
    if not meta_rows or not (meta_rows[0].get("slug") or "").strip():
        print("source/meta.csv is missing a \"slug\" column/value.", file=sys.stderr)
        sys.exit(1)
    slug = meta_rows[0]["slug"].strip()
    version = (meta_rows[0].get("version") or "").strip()
    if not version:
        print("source/meta.csv is missing a \"version\" column/value.", file=sys.stderr)
        sys.exit(1)

    referenced = collect_referenced_filenames(
        meta_rows,
        read_csv_text(units_text),
        read_csv_text(cards_text),
        read_csv_text(pronunciations_text) if pronunciations_text is not None else (),
    )
    missing = []
    resolved = {}
    for filename in referenced:
        path = find_media_file(source_dir, filename)
        if path is None:
            missing.append(filename)
        else:
            resolved[filename] = path
    if missing:
        print(
            "Referenced but not found (checked source/, source/images/, source/media/): "
            + ", ".join(missing),
            file=sys.stderr,
        )
        sys.exit(1)

    out_path = os.path.join(course_dir, f"{slug}.zip")
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta.csv", meta_text)
        zf.writestr("units.csv", units_text)
        zf.writestr("cards.csv", cards_text)
        if glossary_text is not None:
            zf.writestr("glossary.csv", glossary_text)
        if pronunciations_text is not None:
            zf.writestr("pronunciations.csv", pronunciations_text)
        for name, text in articles.items():
            zf.writestr("articles/" + name, text)
        for filename, path in resolved.items():
            zf.write(path, filename)

    yaaddi_name = f"{slug}.yaaddi"
    yaaddi_path = os.path.join(course_dir, yaaddi_name)
    yaaddi_buf = io.BytesIO()
    source_json = detect_source_metadata(course_dir)
    with zipfile.ZipFile(yaaddi_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("meta.csv", meta_text)
        zf.writestr("units.csv", units_text)
        zf.writestr("cards.csv", cards_text)
        if glossary_text is not None:
            zf.writestr("glossary.csv", glossary_text)
        if pronunciations_text is not None:
            zf.writestr("pronunciations.csv", pronunciations_text)
        if source_json is not None:
            zf.writestr("source.json", source_json)
        for name, text in articles.items():
            zf.writestr("articles/" + name, text)
        for filename, path in resolved.items():
            zf.write(path, filename)
    with open(yaaddi_path, "wb") as f:
        f.write(YAADDI_COURSE_HEADER)
        f.write(yaaddi_buf.getvalue())

    meta_json_path = os.path.join(course_dir, "meta.json")
    if os.path.isfile(meta_json_path):
        with open(meta_json_path, encoding="utf-8") as f:
            meta_json = json.load(f)
        if meta_json.get("yaaddiFile") != yaaddi_name:
            meta_json["yaaddiFile"] = yaaddi_name
            with open(meta_json_path, "w", encoding="utf-8", newline="\n") as f:
                json.dump(meta_json, f, indent=2, ensure_ascii=False)
                f.write("\n")

    size_kb = round(os.path.getsize(out_path) / 1024)
    glossary_note = " + glossary.csv" if glossary_text is not None else ""
    if articles:
        glossary_note += f" + {len(articles)} article(s)"
    print(
        f"Wrote {out_path} and {yaaddi_path} ({size_kb} KB — meta/units/cards.csv{glossary_note} + {len(resolved)} media file(s))",
        file=sys.stderr,
    )
    print(f"slug={slug} version={version}")


if __name__ == "__main__":
    main()
