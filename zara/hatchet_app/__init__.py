"""The only package that imports the Hatchet SDK.

The seam the lab's functions tier keeps (labfn/ imports no engine): swapping
Hatchet for Temporal would rewrite this package and nothing else. Everything a
task does is a call into zara.* that the CLI can also make without Hatchet.
"""
