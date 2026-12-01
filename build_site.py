#!/usr/bin/env python3
"""Fetch the rebuttal Google Doc (link-shared, no auth), parse it, and render index.html + version.json.

Exit codes: 0 = ok (written or unchanged), 1 = fetch/parse/sanity failure (nothing written, site stays as is).
Usage: python3 build_site.py [--force] [--html-file local.html]
"""
import datetime
import hashlib
import json
import os
import re
import sys
import urllib.request
from html.parser import HTMLParser

DOC_ID = "1Fm5zYyYFhYx1_kKEVsWMmdm_pJsPrp-PewDC64tcuCs"
EXPORT_URL = "https://docs.google.com/document/d/%s/export?format=html" % DOC_ID
TITLE = "LayCraft: Crafting Layout Patterns from Language Instructions and Design Rules"
REVIEWERS = ["jPWX", "eRvy", "7evH"]
HERE = os.path.dirname(os.path.abspath(__file__))
# Apps Script web app (Feedback.gs) that stores comments and suggested edits in a separate Sheet.
# Empty = the page shows no feedback UI.
FEEDBACK_URL = "https://script.google.com/macros/s/AKfycbxU-WIxKX9HHKioo-sY5GNy_mwyHLIp7eFSz_RQB35Ivb1s5js1eBhmCfLc12QZMG_6RA/exec"
KST = datetime.timezone(datetime.timedelta(hours=9))


def fail(msg):
    print("ERROR:", msg, file=sys.stderr)
    sys.exit(1)


def fetch(path=None):
    if path:
        return open(path, encoding="utf-8").read()
    req = urllib.request.Request(EXPORT_URL, headers={"User-Agent": "laycraft-preview-sync/1.0"})
    with urllib.request.urlopen(req, timeout=40) as r:
        if r.status != 200:
            fail("HTTP %s" % r.status)
        return r.read().decode("utf-8", errors="replace")


class DocParser(HTMLParser):
    """Docs HTML export -> list of {kind:'P', txt, md, head, bullet} / {kind:'T', rows}.

    txt is the plain text (used to find headings and to classify lines); md is the same text
    with Google Docs bold turned into Markdown **bold**, which is what the page renders.
    """

    def __init__(self, bold_classes=(), italic_classes=()):
        super().__init__(convert_charrefs=True)
        self.els, self.cur, self.table, self.row, self.cell = [], None, None, None, None
        self.skip, self.in_body, self.li_depth = 0, False, 0
        self.bold_classes, self.spans = set(bold_classes), []
        self.italic_classes = set(italic_classes)
        # Google Docs comments: inline markers "<sup><a href="#cmnt1">[a]</a></sup>" and, at the end of
        # the export, the comment threads themselves ("<a id="cmnt1">[a]</a>comment text"). Neither is
        # part of a response: skip marker text, and stop reading at the first comment thread.
        self.cmnt_a, self.done = 0, False

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "a" and self.in_body:
            a = dict(attrs)
            if re.match(r"^cmnt\d+$", a.get("id") or ""):
                self.done, self.cur = True, None
                return
            if (a.get("href") or "").startswith("#cmnt"):
                self.cmnt_a += 1
                return
        if tag in ("style", "script", "head"):
            self.skip += 1
        elif tag == "body":
            self.in_body = True
        elif not self.in_body:
            return
        elif tag == "span":
            a = dict(attrs)
            cls, sty = set((a.get("class") or "").split()), a.get("style") or ""
            self.spans.append((bool(self.bold_classes & cls) or bool(re.search(r"font-weight:\s*(700|bold)", sty)),
                               bool(self.italic_classes & cls) or bool(re.search(r"font-style:\s*italic", sty))))
        elif tag == "table":
            self.table = []
        elif tag == "tr" and self.table is not None:
            self.row = []
        elif tag == "td" and self.row is not None:
            self.cell = []
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "li") and self.cell is None:
            self.cur = dict(kind="P", parts=[], head=tag[0] == "h", bullet=tag == "li")
        elif tag == "br":
            self._add("\u000b")

    def handle_endtag(self, tag):
        if self.done:
            return
        if tag == "a" and self.cmnt_a:
            self.cmnt_a -= 1
            return
        if tag in ("style", "script", "head"):
            self.skip = max(0, self.skip - 1)
        elif tag == "span" and self.spans:
            self.spans.pop()
        elif tag in ("p", "br") and self.cell is not None:
            self.cell.append(" ")
        elif tag == "td" and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.table.append(self.row)
            self.row = None
        elif tag == "table" and self.table is not None:
            self.els.append(dict(kind="T", rows=self.table))
            self.table = None
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6", "p", "li") and self.cur is not None and self.cell is None:
            c = self.cur
            txt = "".join(s for s, _ in c["parts"]).replace("\r", "")
            md = txt if c["head"] else bold_md(c["parts"]).replace("\r", "")
            self.els.append(dict(kind="P", txt=txt, md=md, head=c["head"], bullet=c["bullet"]))
            self.cur = None

    def _add(self, s):
        if self.cell is not None:
            self.cell.append(s)
        elif self.cur is not None:
            self.cur["parts"].append((s, self.spans[-1] if self.spans else (False, False)))

    def handle_data(self, data):
        if self.skip or not self.in_body or self.done or self.cmnt_a:
            return
        self._add(data.replace("\xa0", " "))


def bold_md(parts):
    """[(text, (bold, italic)), ...] -> text with each styled run wrapped in Markdown markers:
    **bold**, *italic*, ***both***.

    Adjacent pieces with the same style are merged first, and spaces at the edges of a run go outside
    the markers, because Markdown ignores "** word**". A run that already carries literal asterisks
    (the Markdown tables typed into the doc) is left as typed.
    """
    runs = []
    for s, st in parts:
        st = tuple(st) if isinstance(st, (tuple, list)) else (bool(st), False)
        if runs and runs[-1][1] == st:
            runs[-1][0] += s
        else:
            runs.append([s, st])
    out = []
    for s, (b, it) in runs:
        core = s.strip()
        mark = "*" * ((2 if b else 0) + (1 if it else 0))
        if not mark or not core or core.startswith("*") or core.endswith("*"):
            out.append(s)
            continue
        lead, trail = s[:len(s) - len(s.lstrip())], s[len(s.rstrip()):]
        out.append(lead + mark + core + mark + trail)
    return "".join(out)


def parse(html):
    css = "".join(re.findall(r"<style[^>]*>(.*?)</style>", html, re.S))
    p = DocParser(re.findall(r"\.(c\d+)\{[^}]*font-weight:\s*(?:700|bold)", css),
                  re.findall(r"\.(c\d+)\{[^}]*font-style:\s*italic", css))
    p.feed(html)
    return p.els


# ---- paragraph kind logic (OpenReview paste-ready conversion) ----
def is_row(t):
    return t.startswith("|") or bool(re.match(r"^-(\|-)+$", t)) or (" | " in t and not t.startswith("Table R"))


def kind(e):
    if e["bullet"]:
        return "B"
    if is_row(e["txt"]):
        return "R"
    if re.match(r"^Table R\d+\.", e["txt"]):
        return "C"
    return "N"


OK_PAIRS = {("B", "B"), ("R", "R"), ("C", "R"), ("N", "B")}


def head_idx(els, pred):
    for i, e in enumerate(els):
        if e["kind"] == "P" and e["head"] and pred(" ".join(e["txt"].split())):
            return i
    return None


def latest_pred(els, base_re):
    """Start predicate for the newest version of a response heading: "X - v3" wins over "X - v2", which
    wins over a plain "X" (version 1). The Doc keeps older versions in place, so the page follows the
    newest one. With no matching heading the plain prefix match is returned (the greeting fallback in
    response() still applies)."""
    best, best_v = None, -1
    for e in els:
        if e["kind"] == "P" and e["head"]:
            t = " ".join(e["txt"].split())
            m = re.match(r"^(?:%s)(?:\s*[-–—]\s*v(\d+))?$" % base_re, t, re.I)
            if m:
                v = int(m.group(1)) if m.group(1) else 1
                if v > best_v:
                    best, best_v = t, v
    if best is None:
        return lambda t: bool(re.match(r"^(?:%s)" % base_re, t))
    return lambda t: t == best


def response(els, start_pred, greet_re):
    i = head_idx(els, start_pred)
    if i is not None:
        j = i + 1
    else:  # fall back to the greeting line
        j = next((k for k, e in enumerate(els) if e["kind"] == "P" and re.match(greet_re, e["txt"], re.I)), None)
        if j is None:
            raise KeyError("response start not found")
    seg = []
    for e in els[j:]:
        if e["kind"] == "P" and e["head"]:
            break
        seg.append(e)
    while seg and (seg[0]["kind"] != "P" or not seg[0]["txt"].strip()):
        seg.pop(0)
    keep = []
    for k, e in enumerate(seg):
        if e["kind"] == "T":
            continue  # native Docs table duplicates the Markdown table above it
        if e["txt"] == "" and k + 1 < len(seg) and seg[k + 1]["kind"] == "T":
            continue
        keep.append(e)
    while keep and keep[-1]["txt"].strip() == "":
        keep.pop()
    if not keep:
        raise KeyError("empty response")
    raw = "\n".join(e["md"] for e in keep)
    lines = []
    for a, b in zip([None] + keep[:-1], keep):
        if a is not None and a["txt"] != "" and b["txt"] != "" and (kind(a), kind(b)) not in OK_PAIRS:
            lines.append("")
        lines.append(("- " if b["bullet"] else "") + b["md"])
    return dict(raw=raw, ready=canon("\n".join(lines)))


def canon(md):
    """Drop characters that cannot change how OpenReview renders the text, so the count is the number
    of characters you must type to get exactly this rendering (Markdown, marked gfm, breaks: false).

    - a vertical tab (a soft line break in the Doc) renders as a space: write a space;
    - runs of spaces between two non-space characters render as one space (inline code excepted);
    - trailing spaces: one never renders; two or more matter only as a forced break inside a paragraph,
      so they are dropped at the end of a block (before a blank line, a list item, a table row, the end);
    - several blank lines render like one.
    Text containing a fenced code block is left as is.
    """
    if "```" in md or "~~~" in md:
        return md
    md = md.replace("\v", " ")
    lines = md.split("\n")
    out = []
    for i, line in enumerate(lines):
        if not line.strip():
            out.append("")
            continue
        lead = line[:len(line) - len(line.lstrip(" "))]
        body = line[len(lead):]
        parts = re.split(r"(`+[^`]*`+)", body)  # keep inline code untouched
        body = "".join(p if p.startswith("`") else re.sub(r"(?<=\S) {2,}(?=\S)", " ", p) for p in parts)
        stripped = body.rstrip(" \t")
        trail = len(body) - len(stripped)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        block_end = (not nxt.strip()) or nxt.lstrip().startswith(("- ", "* ", "+ ", "|", "#", ">")) \
            or bool(re.match(r"^\s*\d+[.)] ", nxt)) or is_row(line.strip())
        out.append(lead + (stripped if trail < 2 or block_end else body))
    out = [minimize_line(l) for l in out]
    md = re.sub(r"\n{3,}", "\n\n", "\n".join(out))
    return md.strip("\n")


def minimize_line(line):
    """Shorter spelling of one line with the same rendering: bold phrases separated only by spaces are
    merged ("**a** **b**" -> "**a b**"), and table rows lose their outer pipes and the spaces around
    pipes (cells are trimmed when rendered). Lines with inline code or escaped pipes are left alone."""
    if "`" in line or "\\|" in line:
        return line
    if "***" not in line:
        line = _merge_bold(line)
    return _min_table(line)


def _merge_bold(line):
    prev = None
    while prev != line:
        prev = line
        line = re.sub(r"\*\*([^*\n]*[^*\s])\*\*( +)\*\*([^*\s][^*\n]*?)\*\*", r"**\1\2\3**", line, count=1)
    return line


def _min_table(line):
    t = line.strip()
    if "|" in t and is_row(t):
        cells = [c.strip() for c in t.strip("|").split("|")]
        if len(cells) >= 2:
            if all(re.match(r"^:?-+:?$", c) for c in cells):
                cells = [(":" if c.startswith(":") else "") + "-" + (":" if c.endswith(":") and len(c) > 1 else "") for c in cells]
            row = "|".join(cells)
            if re.match(r"^([-+*#>]|\d+[.)])", row) and not all(re.match(r"^:?-:?$", c) for c in cells):
                row = "|" + row
            return row
    return line


def review(els, name):
    i = head_idx(els, lambda t: t == "Reviewer " + name)
    if i is None:
        raise KeyError("Reviewer " + name)
    fields, cur = [], None
    for e in els[i + 1:]:
        if e["kind"] != "P":
            continue
        t = " ".join(e["txt"].split())
        if e["head"]:
            if t.startswith("Response") or t.startswith("Reviewer"):
                break
            if not t:
                continue
            cur = dict(name=t, parts=[])
            fields.append(cur)
        elif cur is not None and e["txt"].strip():
            cur["parts"].append(("- " if e["bullet"] else "") + e["md"])
    out = []
    for f in fields:
        md = ""
        for k, part in enumerate(f["parts"]):
            if k:
                md += "\n" if (part.startswith("- ") and f["parts"][k - 1].startswith("- ")) else "\n\n"
            md += part
        out.append(dict(name=f["name"], md=md))
    if not out:
        raise KeyError("no fields for " + name)
    return out


def build_data(els):
    tbl = next((e for e in els if e["kind"] == "T" and e["rows"] and e["rows"][0][:2] == ["Reviewer", "Overall"]), None)
    if tbl is None:
        raise KeyError("score table")
    hdr = tbl["rows"][0]
    scores = {r[0]: dict(zip(hdr[1:], r[1:])) for r in tbl["rows"][1:] if r and r[0] in REVIEWERS}
    responses = {"General": response(els, latest_pred(els, r"General Response"), r"^Dear reviewers? and AC")}
    for r in REVIEWERS:
        responses[r] = response(els, latest_pred(els, r"Response\s*\(%s\)" % re.escape(r)),
                                r"^Dear reviewer %s" % re.escape(r))
    revs = [dict(id=r, fields=review(els, r)) for r in REVIEWERS]
    # Reviews exactly as OpenReview shows them (reviews.json, read from the forum); the Doc copy is the fallback.
    rpath = os.path.join(HERE, "reviews.json")
    if os.path.exists(rpath):
        orv = {x["id"]: x for x in json.load(open(rpath, encoding="utf-8")).get("reviews", [])}
        for rv in revs:
            if rv["id"] in orv:
                rv["or"] = orv[rv["id"]]
    return dict(title=TITLE, scores=scores, reviews=revs, responses=responses)


def sanity(data):
    for r in REVIEWERS:
        if r not in data["scores"]:
            fail("missing score row for " + r)
    for k, v in data["responses"].items():
        if len(v["ready"]) < 200:
            fail("response %s suspiciously short" % k)


def main():
    force = "--force" in sys.argv
    local = sys.argv[sys.argv.index("--html-file") + 1] if "--html-file" in sys.argv else None
    try:
        html = fetch(local)
        if "General Response" not in html:
            fail("export does not look like the rebuttal doc (sign-in page / permissions changed?)")
        data = build_data(parse(html))
    except SystemExit:
        raise
    except Exception as ex:  # noqa: BLE001
        fail("parse failed: %r" % (ex,))
    sanity(data)

    tpl = open(os.path.join(HERE, "template.html"), encoding="utf-8").read()
    assert "__DATA__" in tpl and "__FEEDBACK_URL__" in tpl and "__SUMMARIES__" in tpl
    tpl = tpl.replace("__FEEDBACK_URL__", FEEDBACK_URL)
    # Hand-written one-line summaries for the Summaries view (summaries.json, optional).
    spath = os.path.join(HERE, "summaries.json")
    summ = json.load(open(spath, encoding="utf-8")) if os.path.exists(spath) else {}
    tpl = tpl.replace("__SUMMARIES__", json.dumps(summ, ensure_ascii=False).replace("</", "<\\/"))
    # The page changes when the Doc text or the template changes, so both go into the version hash.
    sha = hashlib.sha256((json.dumps(data, sort_keys=True, ensure_ascii=False) + tpl).encode("utf-8")).hexdigest()
    vpath = os.path.join(HERE, "version.json")
    old = json.load(open(vpath)) if os.path.exists(vpath) else {}
    if old.get("sha") == sha and not force:
        print("unchanged", sha[:10])
        return
    data["built"] = datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M KST")
    data["rev"] = sha[:10]
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    open(os.path.join(HERE, "index.html"), "w", encoding="utf-8").write(tpl.replace("__DATA__", blob))
    json.dump(dict(sha=sha, built=data["built"]), open(vpath, "w"))
    for k, v in data["responses"].items():
        print("%-8s paste-ready %5d / 5000" % (k, len(v["ready"].encode("utf-16-le")) // 2))
    print("updated", sha[:10], data["built"])


if __name__ == "__main__":
    main()
