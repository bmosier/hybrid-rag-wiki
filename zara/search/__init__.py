"""Hybrid retrieval: four retrievers, fused by rank, tiered by lifecycle.

    query ─┬─ lexical   BM25 over the stored tsvector (IDF from lexeme_df)
           ├─ literal   typed identifiers, matched by equality
           ├─ dense     the active embedding space, exact scan
           └─ entities  aliases → the service card, and chunks along typed edges
                 │
           weighted RRF with rank offsets δ  →  tiers (main / history / excluded)
                 │
           diversity cap  →  optional rerank, fused back by RRF  →  results + card

Every result carries *why* -- its rank and score in each retriever, the
literals and entities that matched, the offset applied -- because a ranking
nobody can explain cannot be tuned by anyone who did not write it.
"""
