"""Turning source files into documents, sections and chunks.

One parse per file feeds everything downstream: the chunker, the link and
entity extractors, and the site renderer. That is the whole reason this
project renders its own wiki (docs/architecture.md §0) -- a second markdown
parser would disagree about anchors and section boundaries, and each
disagreement is a citation that lands in the wrong place.
"""
