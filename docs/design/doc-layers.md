# Doc layers: read this before adding anything to AGENTS.md / REVIEW_GUIDE.md

> Origin (ported from dev-harness via local_llm): dev-harness's AGENTS.md grew to 1MB with a 49,000-char longest line
> -- an agent **physically could not read it** (one Read is ~25k tokens, lines over 2000 chars are truncated, and
> without a limit only the first 2000 lines are read), so the read gate could only prove "opened".
> Root cause: the docs-sync gate forced every behavior change to touch navigation files, so details, history and
> incidents all piled up in the navigation layer.
> This repo made "readable in one go" a machine gate from day one: `tests/test_doc_layers.py`, with rules and exact
> caps in `devtools/lib/doclayers.py` (the numbers live only there; this doc does not restate them).

## 1. What goes in each layer

| Layer | File | What goes in | What never goes in |
|---|---|---|---|
| ① Repo navigation | `AGENTS.md` | what the repo is, directory -> design doc, hard gates at a glance (one line per gate), "I want to change X" routing table, common commands, hard rules (one sentence each) | details, history or measurements of any feature |
| ② Coding rules | `REVIEW_GUIDE.md` | summaries of core rules / test hygiene / DoD (one paragraph each) + pointers to the checks | the checks themselves (in `devtools/lib/`), long arguments |
| ③ Design docs | `docs/design/<feature>.md` · `docs/integration/<caller>.md` | every detail: contracts, commands, flags, env, where checks live, why it was decided this way, known limits, incident write-ups | -- no size cap, but no line over the cap (Read truncates) |
| ⑤ Pitfalls | `docs/pitfalls/<area>/<topic>.md` | reusable implementation pitfalls (format and areas: `docs/pitfalls/README.md`) | feature descriptions (those are ③) |
| ⑤b Knowledge-base indexes (generated) | `docs/README.md` (top-level index) · `docs/pitfalls/<area>/README.md` (area index) | area table, one line per design doc / path / test / pitfall card per area -- all computed by `devtools/kb render` from `devtools/lib/kb.py` + the cards | any hand-written content (the next render overwrites it; lint reports `stale-render`) |
| ⑥ Release notes | `CHANGELOG.md` | one `## X.Y.Z` section per version: what changed, what callers must do | a development diary |
| ⑦ Human entry point | `README.md` | what it is, how to install, where to read next | operational details for agents |

## 2. Where new things go

| You are adding | Write it in | Also |
|---|---|---|
| a feature / CLI subcommand / flag / env var | ③ that feature's design doc (create one if none) | a new design doc must belong to an area (`docs` in `kb.AREAS`, else lint `orphan-doc`); docs-sync requires at least one `docs/**.md` change in the same commit (`docs/pitfalls/` and the generated `docs/README.md` do not count) |
| a code file / directory | code | a rule in `kb.ROUTES` must cover it (else lint `unrouted`), then `devtools/kb render` |
| a pitfall | ⑤ `docs/pitfalls/<area>/<topic>.md` | `devtools/kb render`; if the area is full, split it (§4) |
| a hard gate (hook / lint / git hook) | a new section in `docs/design/dev-gates.md` | **one line** in AGENTS.md §1; if people changing code must know it, one sentence in REVIEW_GUIDE.md |
| a new coding rule / test-hygiene rule | check in `devtools/lib/`, explanation in `docs/design/dev-gates.md` | **a one-paragraph summary** + pointer in REVIEW_GUIDE.md |
| measurements / incident write-ups / history of rule changes | the matching section of ③ | never in ① or ② |

## 3. How long

- One navigation line (a table row in ①): entry point + design doc path + one hard rule if needed; two sentences or
  more = belongs in a design doc.
- One rule (a paragraph in ②): one sentence to one paragraph, with pointers for the rest.
- Single line: no line in any .md may exceed the cap (the lint scans every .md); break long sentences at sentence
  ends.
- Whole file: ①, ② and this file, plus **every doc the read gate requires to be fully read** (the two index kinds in
  ⑤b + each area's design docs) have size and line-count caps (`devtools/lib/doclayers.py::size_governed`): anything
  the read gate requires you to read in full must fit in one Read.
- One area: card count and "total bytes the read gate requires" are capped (`devtools/lib/kb.py::MAX_AREA_CARDS` /
  `MAX_AREA_READ_BYTES`; rationale in the module docstring).

## 4. What to do when over a cap

1. **Move down, do not pile up**: move the excess into ③ (or a new design doc) and leave a one-line pointer.
   A design doc itself is over the cap -> split it by section into two, both belonging to that area (`kb.AREAS`).
   **Too many entries -> split the area**: an area with too many cards / too much required reading -> split into two
   areas (one more line in `AREAS`, separate `ROUTES`, move the cards, `devtools/kb render`).
2. Do not raise the caps in `devtools/lib/doclayers.py`, delete the lint, or exempt a file -- the caps come from
   measuring the tool (what one Read can take); raising them = another "opened but not read".

## 5. Related machine gates

| Gate | What it governs | Rules |
|---|---|---|
| `tests/test_doc_layers.py` | size / line count / line length of ①, ② and this file plus the knowledge-base docs the read gate requires in full; line length of every .md | `devtools/lib/doclayers.py` |
| `tests/test_kb.py` | knowledge-base structure: areas, routes, design-doc ownership, area caps, indexes are generated | `devtools/lib/kb.py` |
| `tests/test_md_tables.py` | table column counts in every .md | `devtools/lib/mdtables.py` |
| docs-sync (`bash_gate` + `githooks/commit-msg`) | a behavior change must update a design doc in the same commit (which .md counts: `doclayers.is_feature_doc`) | `devtools/lib/docssync.py` |
| `tests/test_doc_flag_parity.py` / `tests/test_doc_default_parity.py` | flags shown in docs are really accepted / restated numeric defaults match the code | `devtools/lib/docflags.py` / `docdefaults.py` |
