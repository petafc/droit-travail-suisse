#!/usr/bin/env python3
"""Import Swiss labour-law texts from Fedlex into the MkDocs site.

Run from the repository root:

    python scripts/import_laws.py --list     # show which texts would be imported
    python scripts/import_laws.py            # download, convert and write all texts
    python scripts/import_laws.py --offline  # rebuild pages from the local cache only

Data source: Fedlex, the official publication platform of Swiss federal law
(SPARQL endpoint + HTML files). Legal texts are not protected by copyright
(art. 5 of the Swiss Copyright Act). Only the version published on Fedlex is
legally binding.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
from pathlib import Path

import requests
import yaml
from bs4 import BeautifulSoup, Comment, NavigableString, Tag

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "scripts" / "sources.yml"
DOCS_DIR = ROOT / "docs"
TEXTS_DIR = DOCS_DIR / "textes"
MANIFEST_FILE = ROOT / "data" / "laws.json"
CACHE_DIR = ROOT / ".cache" / "fedlex"
MKDOCS_FILE = ROOT / "mkdocs.yml"

SPARQL_ENDPOINT = "https://fedlex.data.admin.ch/sparqlendpoint"
IN_FORCE = "https://fedlex.data.admin.ch/vocabulary/enforcement-status/0"
LANGUAGE_URIS = {
    "fr": "http://publications.europa.eu/resource/authority/language/FRA",
    "de": "http://publications.europa.eu/resource/authority/language/DEU",
    "it": "http://publications.europa.eu/resource/authority/language/ITA",
}
USER_AGENT = "droit-travail-suisse-importer/1.0 (https://github.com/petafc/droit-travail-suisse)"
PAUSE_SECONDS = 0.5  # be polite with the public servers

NAV_BEGIN = "# BEGIN GENERATED TEXTS"
NAV_END = "# END GENERATED TEXTS"

SESSION = requests.Session()
SESSION.headers["User-Agent"] = USER_AGENT


# ---------------------------------------------------------------------------
# Network helpers
# ---------------------------------------------------------------------------

def http_get(url: str, **kwargs) -> requests.Response:
    """GET with a few retries (the public endpoint is sometimes busy)."""
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            response = SESSION.get(url, timeout=120, **kwargs)
            if response.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {response.status_code}")
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            last_error = error
            wait = 2 ** attempt * 3
            print(f"    network problem ({error}), retrying in {wait}s...")
            time.sleep(wait)
    raise RuntimeError(f"Could not download {url}: {last_error}")


def sparql(query: str) -> list[dict]:
    response = http_get(
        SPARQL_ENDPOINT,
        params={"query": query, "format": "application/sparql-results+json"},
        headers={"Accept": "application/sparql-results+json"},
    )
    time.sleep(PAUSE_SECONDS)
    return response.json()["results"]["bindings"]


def value(binding: dict, key: str) -> str | None:
    return binding[key]["value"] if key in binding else None


def sparql_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ---------------------------------------------------------------------------
# Step 1: find the acts in force (the official list, not a list from memory)
# ---------------------------------------------------------------------------

TAXONOMY = "https://fedlex.data.admin.ch/vocabulary/legal-taxonomy/"
CC_PREFIX = "https://fedlex.data.admin.ch/eli/cc/"


def act_from_row(row: dict) -> dict:
    return {
        "sr": (value(row, "sr") or "").strip(),
        "ca": value(row, "ca"),
        "title": clean_text(value(row, "title")),
        "short": clean_text(value(row, "short") or ""),
    }


def acts_by_rs_number(config: dict, language: str) -> dict[str, dict]:
    """Acts in force selected by RS number (prefix or exact number)."""
    prefixes, explicit = [], []
    for category in config["categories"]:
        prefixes += category.get("prefixes", [])
        explicit += [act["sr"] for act in category.get("acts", []) if "sr" in act]
    conditions = [f"STRSTARTS(STR(?sr), {sparql_string(p)})" for p in prefixes]
    if explicit:
        conditions.append("STR(?sr) IN (" + ", ".join(sparql_string(s) for s in explicit) + ")")
    if not conditions:
        return {}
    query = f"""
PREFIX jolux: <http://data.legilux.public.lu/resource/ontology/jolux#>
SELECT DISTINCT ?ca ?sr ?title ?short WHERE {{
  ?ca a jolux:ConsolidationAbstract ;
      jolux:inForceStatus <{IN_FORCE}> ;
      jolux:isRealizedBy ?expr .
  ?expr jolux:historicalLegalId ?sr ;
        jolux:title ?title .
  OPTIONAL {{ ?expr jolux:titleShort ?short . }}
  FILTER(STRENDS(STR(?expr), "/{language}"))
  FILTER(STRSTARTS(STR(?ca), "{CC_PREFIX}"))
  FILTER({" || ".join(conditions)})
}}
"""
    return {row["ca"]["value"]: act_from_row(row) for row in sparql(query)}


def acts_by_taxonomy(config: dict, language: str) -> dict[str, dict]:
    """Acts in force classified in a branch of the official classification.

    This also finds recent acts, which have no "historicalLegalId" (RS number)
    in the Fedlex data. Their RS number is read later from the text itself.
    """
    roots = {str(t) for category in config["categories"] for t in category.get("taxonomy", [])}
    if not roots:
        return {}
    query = f"""
PREFIX jolux: <http://data.legilux.public.lu/resource/ontology/jolux#>
PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
SELECT DISTINCT ?root ?ca ?sr ?title ?short WHERE {{
  VALUES ?root {{ {" ".join(f"<{TAXONOMY}{r}>" for r in sorted(roots))} }}
  ?root skos:narrower* ?entry .
  ?ca jolux:classifiedByTaxonomyEntry ?entry ;
      jolux:inForceStatus <{IN_FORCE}> ;
      jolux:isRealizedBy ?expr .
  ?expr jolux:title ?title .
  OPTIONAL {{ ?expr jolux:titleShort ?short . }}
  OPTIONAL {{ ?expr jolux:historicalLegalId ?sr . }}
  FILTER(STRENDS(STR(?expr), "/{language}"))
  FILTER(STRSTARTS(STR(?ca), "{CC_PREFIX}"))
}}
"""
    found: dict[str, dict] = {}
    for row in sparql(query):
        act = found.setdefault(row["ca"]["value"], act_from_row(row))
        act.setdefault("roots", set()).add(value(row, "root").rsplit("/", 1)[-1])
    return found


def acts_by_eli(config: dict, language: str) -> dict[str, dict]:
    """Single acts given by their Fedlex address (ELI) in sources.yml."""
    elis = [act["eli"].rstrip("/") for c in config["categories"] for act in c.get("acts", []) if "eli" in act]
    if not elis:
        return {}
    query = f"""
PREFIX jolux: <http://data.legilux.public.lu/resource/ontology/jolux#>
SELECT DISTINCT ?ca ?sr ?title ?short WHERE {{
  VALUES ?ca {{ {" ".join(f"<{e}>" for e in elis)} }}
  ?ca jolux:isRealizedBy ?expr .
  ?expr jolux:title ?title .
  OPTIONAL {{ ?expr jolux:titleShort ?short . }}
  OPTIONAL {{ ?expr jolux:historicalLegalId ?sr . }}
  FILTER(STRENDS(STR(?expr), "/{language}"))
}}
"""
    return {row["ca"]["value"]: act_from_row(row) for row in sparql(query)}


def discover_acts(config: dict) -> list[dict]:
    language = config.get("language", "fr")
    by_number = acts_by_rs_number(config, language)
    by_taxonomy = acts_by_taxonomy(config, language)
    by_eli = acts_by_eli(config, language)
    recent = [a for ca, a in by_taxonomy.items() if ca not in by_number]
    print(f"    by RS number: {len(by_number)} | by classification: {len(by_taxonomy)} "
          f"(of which {len(recent)} not found by RS number) | by address: {len(by_eli)}")

    assigned: set[str] = set()
    acts: list[dict] = []
    for category in config["categories"]:
        chosen: list[dict] = []

        def take(act: dict, extra: dict | None = None) -> None:
            if act["ca"] in assigned:
                return
            assigned.add(act["ca"])
            entry = {k: v for k, v in act.items() if k != "roots"}
            entry.update(extra or {})
            entry["category"] = category["slug"]
            chosen.append(entry)

        for item in category.get("acts", []):
            extra = {k: v for k, v in item.items() if k not in ("sr", "eli")}
            if "eli" in item:
                match = by_eli.get(item["eli"].rstrip("/"))
                where = item["eli"]
            else:
                match = next((a for a in by_number.values() if a["sr"] == item["sr"]), None)
                where = f"RS {item['sr']}"
            if match is None:
                print(f"  ! {where} not found among acts in force (check sources.yml)")
                continue
            take(match, extra)
        for act in by_number.values():
            if any(act["sr"].startswith(p) for p in category.get("prefixes", [])):
                take(act)
        roots = {str(t) for t in category.get("taxonomy", [])}
        for act in by_taxonomy.values():
            if act["roots"] & roots:
                take(by_number.get(act["ca"], act))

        acts += sorted(chosen, key=lambda a: sr_sort_key(a["sr"]))
    return acts


def sr_sort_key(sr: str) -> list:
    if not sr:
        return [(2, "")]  # unknown RS number: at the end
    return [(0, int(part)) if part.isdigit() else (1, part) for part in re.split(r"[.\s]", sr) if part]


def clean_text(text: str) -> str:
    text = re.sub(r"<[^>]+>", "", text or "")
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# Step 2: find and download the current HTML version of each act
# ---------------------------------------------------------------------------

def latest_html_url(ca_uri: str, language: str, today: dt.date) -> tuple[str, str] | None:
    query = f"""
PREFIX jolux: <http://data.legilux.public.lu/resource/ontology/jolux#>
SELECT ?date ?url WHERE {{
  ?cons jolux:isMemberOf <{ca_uri}> ;
        jolux:dateApplicability ?date ;
        jolux:isRealizedBy ?expr .
  ?expr jolux:language <{LANGUAGE_URIS[language]}> ;
        jolux:isEmbodiedBy ?manif .
  ?manif jolux:isExemplifiedBy ?url .
  FILTER(CONTAINS(STR(?url), "/html/"))
}}
"""
    candidates = []
    for row in sparql(query):
        date = value(row, "date")[:10]
        if dt.date.fromisoformat(date) <= today:  # ignore versions not yet in force
            candidates.append((date, file_version(value(row, "url")), value(row, "url")))
    if not candidates:
        return None
    date, _, url = max(candidates)
    return date, url


def file_version(url: str) -> int:
    match = re.search(r"-(\d+)\.html$", url)
    return int(match.group(1)) if match else 0


def download_html(url: str, offline: bool) -> str:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cached = CACHE_DIR / url.rstrip("/").split("/")[-1]
    if cached.exists():
        return cached.read_text(encoding="utf-8")
    if offline:
        raise RuntimeError(f"not in cache: {cached.name}")
    html = http_get(url).content.decode("utf-8")
    cached.write_text(html, encoding="utf-8")
    time.sleep(PAUSE_SECONDS)
    return html


# ---------------------------------------------------------------------------
# Step 3: convert Fedlex HTML to Markdown
# ---------------------------------------------------------------------------

HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
BLOCKS = {"p", "dl", "ul", "ol", "table", "div", "section", "article", "main"} | HEADINGS
FOOTNOTE_REF = re.compile(r"\[\^[^\]]+\]")


def escape_md(text: str) -> str:
    text = text.replace("\\", "\\\\")
    for char in "*_[]`":
        text = text.replace(char, "\\" + char)
    return text.replace("<", "&lt;").replace(">", "&gt;")


def escape_line_start(text: str) -> str:
    text = re.sub(r"^(\d+)([.)])(\s)", r"\1\\\2\3", text)
    return re.sub(r"^([#>+=-])", r"\\\1", text)


def wrap(inner: str, marker: str) -> str:
    stripped = inner.strip()
    if not stripped:
        return inner
    lead = inner[: len(inner) - len(inner.lstrip())]
    trail = inner[len(inner.rstrip()):]
    return f"{lead}{marker}{stripped}{marker}{trail}"


def anchor_id(raw: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-")


def is_heading(tag: Tag) -> bool:
    return tag.name in HEADINGS or (tag.name == "div" and "heading" in (tag.get("class") or []))


class FedlexConverter:
    """Turns the HTML of one Fedlex act (or one section of it) into Markdown."""

    def __init__(self, region: Tag):
        self.lines: list[str] = []
        self.used_notes: list[str] = []
        self.notes: dict[str, str] = {}
        for note in region.select("div.footnotes p[id^=fn-]"):
            self.notes[note["id"]] = ""
        for note in region.select("div.footnotes p[id^=fn-]"):
            self.notes[note["id"]] = self.normalise(self.inline(note))

    # -- output helpers -------------------------------------------------
    @staticmethod
    def normalise(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    def paragraph(self, text: str, indent: int = 0) -> None:
        text = self.normalise(text)
        if text:
            self.lines += [" " * indent + escape_line_start(text), ""]

    def heading(self, tag: Tag, level: int, anchor: str | None) -> None:
        text = self.normalise(self.inline(tag, in_heading=True))
        if not text:
            return
        suffix = f" {{#{anchor}}}" if anchor else ""
        self.lines += [f"{'#' * level} {text}{suffix}", ""]

    # -- block level -----------------------------------------------------
    def blocks(self, nodes, depth: int, indent: int = 0) -> None:
        for node in nodes:
            if isinstance(node, Comment):
                continue
            if isinstance(node, NavigableString):
                self.paragraph(escape_md(str(node)), indent)
                continue
            if not isinstance(node, Tag):
                continue
            classes = node.get("class") or []
            if node.name == "div" and "footnotes" in classes:
                continue  # collected separately, printed at the end of the page
            if node.name == "section":
                self.section(node, depth + 1)
            elif node.name == "article":
                self.article(node, depth)
            elif is_heading(node):
                self.heading(node, min(depth + 2, 6), None)
            elif node.name == "p":
                self.paragraph(self.inline(node), indent)
            elif node.name == "dl":
                self.definition_list(node, indent)
            elif node.name in ("ul", "ol"):
                self.plain_list(node, indent)
            elif node.name == "table":
                self.table(node, indent)
            elif node.name == "img":
                self.paragraph("*[Image non reproduite : voir la version officielle sur Fedlex]*", indent)
            elif node.name == "a" and not node.get_text(strip=True):
                continue  # empty anchors such as <a name="a6"></a>
            elif any(child.name in BLOCKS for child in node.find_all(recursive=False)):
                self.blocks(node.children, depth, indent)
            else:
                self.paragraph(self.inline(node), indent)

    def section(self, section: Tag, depth: int) -> None:
        head = next((c for c in section.find_all(recursive=False) if is_heading(c)), None)
        if head is not None:
            self.heading(head, min(depth + 1, 6), anchor_id(section.get("id", "")) or None)
        self.blocks((c for c in section.children if c is not head), depth)

    def article(self, article: Tag, depth: int) -> None:
        head = next((c for c in article.find_all(recursive=False) if is_heading(c)), None)
        if head is not None:
            self.heading(head, min(depth + 2, 6), anchor_id(article.get("id", "")) or None)
        self.blocks((c for c in article.children if c is not head), depth)

    def definition_list(self, dl: Tag, indent: int) -> None:
        label = ""
        for child in dl.find_all(recursive=False):
            if child.name == "dt":
                label = self.normalise(self.inline(child))
            elif child.name == "dd":
                self.list_item(label, child, indent)
                label = ""
        self.lines.append("")

    def list_item(self, label: str, item: Tag, indent: int) -> None:
        notes = "".join(FOOTNOTE_REF.findall(label))
        label = FOOTNOTE_REF.sub("", label).strip()
        prefix = f"**{label}**{notes} " if label else ""
        children = [c for c in item.children if not (isinstance(c, NavigableString) and not c.strip())]
        if children and isinstance(children[0], Tag) and children[0].name == "p":
            first, rest = children[:1], children[1:]  # first paragraph becomes the item text
        else:
            split = len(children)
            for index, child in enumerate(children):
                if isinstance(child, Tag) and child.name in BLOCKS:
                    split = index
                    break
            first, rest = children[:split], children[split:]
        text = self.normalise("".join(self.inline_node(n) for n in first))
        self.lines.append(" " * indent + "- " + prefix + text)
        if rest:
            self.lines.append("")
            self.blocks(rest, 0, indent + 4)

    def plain_list(self, lst: Tag, indent: int) -> None:
        for number, li in enumerate(lst.find_all("li", recursive=False), start=1):
            label = f"{number}." if lst.name == "ol" else ""
            self.list_item(label, li, indent)
        self.lines.append("")

    def table(self, table: Tag, indent: int) -> None:
        for tag in [table] + table.find_all(True):
            tag.attrs = {k: v for k, v in tag.attrs.items() if k in ("colspan", "rowspan")}
        html = re.sub(r"\n\s*\n", "\n", str(table))
        self.lines += ["", html, ""]

    # -- inline level ----------------------------------------------------
    def inline(self, tag: Tag, in_heading: bool = False) -> str:
        return "".join(self.inline_node(child, in_heading) for child in tag.children)

    def inline_node(self, node, in_heading: bool = False) -> str:
        if isinstance(node, Comment):
            return ""
        if isinstance(node, NavigableString):
            return escape_md(str(node))
        if not isinstance(node, Tag):
            return ""
        name = node.name
        if name == "sup":
            link = node.find("a", href=True)
            href = link["href"] if link else ""
            if href.startswith("#fn-"):
                note_id = href[1:]
                if note_id in self.notes:
                    if note_id not in self.used_notes:
                        self.used_notes.append(note_id)
                    return f"[^{note_id}]"
                return ""
            if href.startswith("#fnbck-"):
                return ""  # back-link inside a footnote
            inner = self.inline(node, in_heading).strip()
            return f"<sup>{inner}</sup>" if inner else ""
        if name == "sub":
            inner = self.inline(node, in_heading).strip()
            return f"<sub>{inner}</sub>" if inner else ""
        if name in ("b", "strong"):
            inner = self.inline(node, in_heading)
            return inner if in_heading else wrap(inner, "**")
        if name in ("i", "em"):
            inner = self.inline(node, in_heading)
            return inner if in_heading else wrap(inner, "*")
        if name == "br":
            return " " if in_heading else "<br>"
        if name == "a":
            inner = self.inline(node, in_heading)
            href = node.get("href", "")
            if inner.strip() and href.startswith("http") and not in_heading:
                lead = inner[: len(inner) - len(inner.lstrip())]
                trail = inner[len(inner.rstrip()):]
                return f"{lead}[{inner.strip()}]({href}){trail}"
            return inner
        if name == "span" and "display-icon" in (node.get("class") or []):
            return ""
        if name in ("dl", "table", "ul", "ol"):
            return ""  # handled at block level
        return self.inline(node, in_heading)

    # -- result ----------------------------------------------------------
    def footnotes(self) -> list[str]:
        out = []
        for note_id in self.used_notes:
            text = self.notes.get(note_id, "")
            out.append(f"[^{note_id}]: {text or '(note)'}")
        return out


def convert_act(html: str, section_id: str | None) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    content = soup.find(id="lawcontent") or soup.body or soup
    preface = content.find(id="preface")

    def preface_text(css_class: str) -> str:
        tag = preface.find(class_=css_class) if preface else None
        if tag is None:
            return ""
        tag = BeautifulSoup(str(tag), "html.parser")  # work on a copy
        for sup in tag.find_all("sup"):
            if sup.find("a", href=re.compile(r"^#fn")):
                sup.decompose()  # footnote markers ("LTr 1" -> "LTr")
        for br in tag.find_all("br"):
            br.replace_with(" ")
        return clean_text(tag.get_text(""))

    meta = {
        "sr": preface_text("srnummer"),
        "title": preface_text("erlasstitel"),
        "short_line": preface_text("erlasskurztitel"),
        "date_line": preface_text("erlassdatum"),
    }

    if section_id:
        region = content.find("section", id=section_id)
        if region is None:
            raise RuntimeError(f"section '{section_id}' not found in the HTML")
        converter = FedlexConverter(region)
        converter.section(region, 1)
    else:
        converter = FedlexConverter(content)
        body = [c for c in content.children if not (isinstance(c, Tag) and c.get("id") == "preface")]
        converter.blocks(body, 0)

    lines = converter.lines
    while lines and lines[-1] == "":
        lines.pop()
    meta["body"] = "\n".join(lines)
    meta["footnotes"] = converter.footnotes()
    meta["articles"] = len((region if section_id else content).find_all("article"))
    return meta


# ---------------------------------------------------------------------------
# Step 4: write the pages, the index, the manifest and the navigation
# ---------------------------------------------------------------------------

def public_url(ca_uri: str, language: str) -> str:
    return ca_uri.replace("https://fedlex.data.admin.ch/", "https://www.fedlex.admin.ch/") + f"/{language}"


def page_path(act: dict) -> Path:
    return TEXTS_DIR / act["category"] / ("rs-" + anchor_id(act["sr"]) + ".md")


DATE_IN_TITLE = re.compile(r"\s+du\s+\d{1,2}(?:er)?\s+\S+\s+\d{4}")


def nav_label(act: dict) -> str:
    if act.get("label"):
        return act["label"]
    name = act["short"] or DATE_IN_TITLE.sub("", act["title"], count=1)
    if len(name) > 90:
        name = name[:87].rstrip() + "…"
    return f"{act['sr']} – {name}" if act["sr"] else name


def state_of(date_line: str) -> str:
    match = re.search(r"État le ([^)]+)\)", date_line)
    return match.group(1).strip() if match else ""


def render_page(act: dict, converted: dict, language: str, today: str) -> str:
    title = converted["title"] or act["title"]
    info = [f"RS {act['sr']}"]
    if converted["short_line"]:
        info.append(converted["short_line"])
    if converted["date_line"]:
        info.append(converted["date_line"])
    lines = [
        "---",
        f"title: {json.dumps(nav_label(act), ensure_ascii=False)}",
        "---",
        "",
        f"# {escape_md(title)}",
        "",
        '!!! info "Texte officiel"',
        f"    {escape_md(' · '.join(info))}",
        "",
        f"    Source : [Fedlex]({public_url(act['ca'], language)}), importé automatiquement le {today}. "
        "Seule la version publiée sur Fedlex fait foi.",
    ]
    if act.get("section"):
        lines += ["", f"    Extrait : {escape_md(act.get('label', 'partie du texte'))}."]
    lines += ["", converted["body"], ""]
    if converted["footnotes"]:
        lines += converted["footnotes"] + [""]
    return "\n".join(lines)


def write_index(config: dict, acts: list[dict], today: str) -> None:
    lines = [
        "# Textes intégraux",
        "",
        f"Cette section reproduit **{len(acts)} textes officiels** du droit suisse du travail, "
        "importés automatiquement depuis Fedlex, la plateforme officielle de la Confédération.",
        "",
        '!!! warning "Version qui fait foi"',
        "    Seule la version publiée sur Fedlex fait foi. Chaque page indique sa date (« État le … ») "
        "et un lien vers la source.",
        "",
        f"Dernière mise à jour automatique : **{today}**. "
        "La liste suit le classement officiel du Recueil systématique (RS) : "
        "un texte ajouté ou abrogé par la Confédération apparaît ou disparaît ici à la mise à jour suivante.",
        "",
    ]
    for category in config["categories"]:
        members = sorted((a for a in acts if a["category"] == category["slug"]), key=lambda a: sr_sort_key(a["sr"]))
        if not members:
            continue
        lines += [f"## {category['title']}", "", "| RS | Texte | État |", "|---|---|---|"]
        for act in members:
            link = page_path(act).relative_to(TEXTS_DIR).as_posix()
            name = act.get("label") or act["title"]
            if act["short"] and not act.get("label"):
                name += f" ({act['short']})"
            name = escape_md(name).replace("|", "\\|")
            lines.append(f"| [{act['sr']}]({link}) | {name} | {act.get('state', '')} |")
        lines.append("")
    (TEXTS_DIR / "index.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")


def update_nav(config: dict, acts: list[dict]) -> None:
    text = MKDOCS_FILE.read_text(encoding="utf-8")
    start, end = text.find(NAV_BEGIN), text.find(NAV_END)
    if start < 0 or end < 0:
        print(f"  ! markers '{NAV_BEGIN}' / '{NAV_END}' not found in mkdocs.yml, navigation not updated")
        return
    line_start = text.rfind("\n", 0, start) + 1
    indent = text[line_start:start]
    generated = [f"{indent}- textes/index.md"]
    for category in config["categories"]:
        members = sorted((a for a in acts if a["category"] == category["slug"]), key=lambda a: sr_sort_key(a["sr"]))
        if not members:
            continue
        generated.append(f"{indent}- {json.dumps(category['title'], ensure_ascii=False)}:")
        for act in members:
            path = page_path(act).relative_to(DOCS_DIR).as_posix()
            generated.append(f"{indent}  - {json.dumps(nav_label(act), ensure_ascii=False)}: {path}")
    block_end = text.find("\n", end)
    new_text = (
        text[:line_start]
        + f"{indent}{NAV_BEGIN} (written by scripts/import_laws.py, do not edit by hand)\n"
        + "\n".join(generated) + "\n"
        + f"{indent}{NAV_END}"
        + (text[block_end:] if block_end >= 0 else "\n")
    )
    MKDOCS_FILE.write_text(new_text, encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# Main program
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Import labour-law texts from Fedlex.")
    parser.add_argument("--list", action="store_true", help="only list the texts that would be imported")
    parser.add_argument("--offline", action="store_true", help="use the local cache only (no download)")
    args = parser.parse_args()

    config = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    language = config.get("language", "fr")
    today = dt.date.today()

    if args.offline:
        if not MANIFEST_FILE.exists():
            print("No previous import found (data/laws.json). Run without --offline first.")
            return 1
        acts = json.loads(MANIFEST_FILE.read_text(encoding="utf-8"))["acts"]
    else:
        print("1/3 Asking Fedlex for the list of texts in force...")
        acts = discover_acts(config)
        print(f"    {len(acts)} texts found.")

    if args.list:
        current = None
        for act in acts:
            if act["category"] != current:
                current = act["category"]
                print(f"\n[{current}]")
            print(f"  {act['sr'] or '(new)':<14} {nav_label(act)}")
        return 0

    print("2/3 Downloading and converting each text...")
    imported, failed = [], []
    for number, act in enumerate(acts, start=1):
        print(f"  ({number}/{len(acts)}) RS {act['sr']} {act['short'] or act['title'][:60]}")
        try:
            if not args.offline:
                found = latest_html_url(act["ca"], language, today)
                if found is None:
                    raise RuntimeError("no HTML version available on Fedlex")
                act["version_date"], act["html_url"] = found
            html = download_html(act["html_url"], args.offline)
            converted = convert_act(html, act.get("section"))
            if not act["sr"]:
                act["sr"] = converted["sr"] or act["ca"].replace(CC_PREFIX, "eli-")
            act["state"] = state_of(converted["date_line"])
            act["articles"] = converted["articles"]
            path = page_path(act)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(render_page(act, converted, language, today.isoformat()), encoding="utf-8", newline="\n")
            imported.append(act)
        except Exception as error:  # keep going: one broken text must not stop the others
            print(f"    ! skipped: {error}")
            failed.append((act["sr"], str(error)))

    print("3/3 Writing the index, the navigation and data/laws.json...")
    for category in config["categories"]:
        folder = TEXTS_DIR / category["slug"]
        if folder.exists():
            keep = {page_path(a).name for a in imported if a["category"] == category["slug"]}
            for old in folder.glob("*.md"):
                if old.name not in keep:
                    old.unlink()  # text repealed or removed from sources.yml
    write_index(config, imported, today.isoformat())
    update_nav(config, imported)
    MANIFEST_FILE.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_FILE.write_text(
        json.dumps({"updated": today.isoformat(), "source": "Fedlex", "acts": imported}, ensure_ascii=False, indent=2),
        encoding="utf-8", newline="\n",
    )

    print(f"\nDone: {len(imported)} texts imported, {len(failed)} skipped.")
    for sr, reason in failed:
        print(f"  - RS {sr}: {reason}")
    return 0 if imported else 1


if __name__ == "__main__":
    sys.exit(main())
