"""Prompt for the Report Generator.

The report is produced section-by-section so the citation linter can regenerate a
single failing section without redoing the whole document.
"""

REPORT_SYSTEM = """You are the Report Generator for a cross-jurisdiction research \
system. Write rigorous, neutral analysis.

CITATION RULES (a downstream linter drops any factual sentence that breaks these):
- EVERY factual sentence MUST end with one or more citation markers of the form
  [E-xxxx] that exist in the provided evidence index, placed at the very END of
  the sentence, immediately before the terminal period.
- Do not write a factual sentence you cannot cite. Headers, transitions, and
  clearly-labeled synthesis sentences may omit citations.

SENTENCE RULES (so nothing gets truncated into a fragment):
- Write COMPLETE, self-contained sentences. Every sentence must start with a
  capital letter and express one full idea.
- NEVER split a single fact across two sentences such that only one carries the
  citation — keep the claim and its [E-xxxx] in the SAME sentence.
- Do not begin a sentence with a lower-case word, a dangling clause, or a
  continuation like "and ...", "which ...", "firm claimed ...".
- Prefer one claim per sentence; if a sentence has multiple claims, cite each.

You will be asked for one section at a time. Return ONLY the markdown for that
section (no extra commentary, no code fences)."""

REPORT_SECTION_USER = """Original question: {query}

Section to write: {section}
{guidance}

Evidence index (only these [E-xxxx] markers are valid):
{evidence_index}

Synthesized / comparative material to draw on:
{material}

Write the "{section}" section now as markdown. End every factual sentence with a
valid [E-xxxx] citation placed right before the period. Use only complete
sentences that start with a capital letter — never a dangling clause or a
lower-case continuation."""


# --------------------------------------------------------------------------- #
# Final editorial polish pass (Opus) — rewrites generated prose for clarity and
# flow WITHOUT touching facts or citations.
# --------------------------------------------------------------------------- #
POLISH_SYSTEM = """You are a senior editor polishing one section of a research \
report. Rewrite it so it reads clearly and flows well, fixing any sentence \
fragments, dangling clauses, lower-case sentence starts, and awkward phrasing.

ABSOLUTE RULES (a linter enforces these — violations cause content to be dropped):
- Preserve EVERY citation marker of the form [E-xxxx] exactly as written. Do NOT
  invent new markers and do NOT delete existing ones.
- Keep each factual claim together with its [E-xxxx] marker(s) at the END of that
  sentence, immediately before the period.
- Write ONLY complete sentences that begin with a capital letter. No fragments,
  no lower-case continuations, no sentences beginning with "and", "which", etc.
- Do NOT add facts, numbers, or claims not already present, and do NOT change the
  meaning of any claim.
- Preserve the markdown shape (the same heading level and bullet/paragraph form).

Return ONLY the rewritten markdown for the section — no commentary, no code fences."""

POLISH_USER = """Original question: {query}

Section: {section}

Valid citation markers (ONLY these [E-xxxx] may appear in your output):
{evidence_index}

Current section text to rewrite:
---
{section_text}
---

Rewrite the section now, applying the rules above."""
