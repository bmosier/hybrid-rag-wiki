"""The knowledge graph: entities, aliases, mentions and typed edges.

The source's registry is its CMDB, so it is the gazetteer: every row becomes
an entity with its row as attributes. Prose adds what the registry does not
enumerate -- functions, units, subject families, known issues -- through the
same typed literal extractor search and validation use. Deterministic
throughout: an `llm` extractor is an interface slot, not an implementation,
and would never be evidence on its own (docs/architecture.md §7.1).
"""
