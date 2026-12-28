"""`zara` -- the whole platform from a shell, with or without Hatchet.

    zara db migrate                 apply migrations (a deploy step)
    zara ingest [--source ID] [--full] [--no-site]
    zara embed [--space ID]         drain the embedding backlog
    zara graph | site | staleness
    zara search "question" [--json] [--retrievers lexical,dense,...]
    zara ask "question"             extractive, then generated if a chat model is bound
    zara spaces list | activate ID
    zara eval [--split dev|holdout|all] [--retrievers ...] [--no-rerank]
    zara models probe               exercise every configured model binding
    zara report freshness           documents that carry what rots but say `never`
    zara serve | worker main|cpu | watch
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import textwrap

from zara import ops
from zara.runtime import Runtime


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


async def _rt(check: bool = True) -> Runtime:
    return await Runtime(name="cli", pool_max=2).start(check_schema=check)


async def cmd_db(args) -> int:
    from zara.db import migrate
    rt = await _rt(check=False)
    try:
        async with rt.pool.acquire() as conn:
            if args.action == "migrate":
                ran = await migrate.migrate(conn)
                print("applied: " + (", ".join(ran) if ran else "nothing -- already current"))
            else:
                await migrate.check(conn)
                print("schema current")
    finally:
        await rt.close()
    return 0


async def cmd_ingest(args) -> int:
    rt = await _rt()
    try:
        await ops.ensure_spaces(rt)
        sources = [args.source] if args.source else [s.id for s in rt.cfg.sources]
        for sid in sources:
            out = await ops.ingest_all(rt, sid, force_full=args.full,
                                       force_tombstones=args.force_tombstones, site=not args.no_site)
            _print(out)
        if args.embed:
            _print(await ops.embed_backlog(rt))
    finally:
        await rt.close()
    return 0


async def cmd_embed(args) -> int:
    rt = await _rt()
    try:
        _print(await ops.embed_backlog(rt, args.space))
    finally:
        await rt.close()
    return 0


async def cmd_simple(args) -> int:
    rt = await _rt()
    try:
        if args.cmd == "graph":
            for s in rt.cfg.sources:
                _print(await ops.ingest_graph(rt, s.id))
        elif args.cmd == "site":
            _print(await ops.build_site(rt, "cli"))
        elif args.cmd == "staleness":
            _print(await ops.staleness_pass(rt))
    finally:
        await rt.close()
    return 0


async def cmd_search(args) -> int:
    from zara.search.engine import SearchEngine
    rt = await _rt()
    try:
        eng = SearchEngine(rt.cfg, rt.pool, rt.embedders(), rt.reranker if not args.no_rerank else None)
        rs = set(args.retrievers.split(",")) if args.retrievers else None
        res = await eng.search(args.query, k=args.k, retrievers=rs, history=args.history)
        if args.json:
            _print(res.as_dict())
            return 0
        if res.card:
            print(f"■ {res.card.name} [{res.card.kind} {res.card.key}] {res.card.state or ''}  {res.card.url}")
            for m in res.card.members:
                print(f"    {m['kind']:9} {m['key']:28} {m['state'] or ''}")
        for n, r in enumerate(res.results, 1):
            badge = "" if r.subject_state == "live" else f" [{r.subject_state}]"
            why = " ".join(f"{k}#{v['rank']}" for k, v in r.why.items() if isinstance(v, dict))
            print(f"{n:2}. {r.path}#{r.anchor}{badge}  ({why}{' δ' + str(r.why['delta']) if r.why.get('delta') else ''})")
            print(textwrap.indent(textwrap.shorten(r.snippet.replace('«', '').replace('»', ''), 220), "    "))
        if res.history:
            print("  history:")
            for r in res.history:
                print(f"    - {r.path}#{r.anchor} [{r.subject_state}]")
        print(f"  {res.timings_ms} space={res.space} degraded={res.degraded}")
    finally:
        await rt.close()
    return 0


async def cmd_ask(args) -> int:
    from zara.search.engine import SearchEngine
    rt = await _rt()
    try:
        eng = SearchEngine(rt.cfg, rt.pool, rt.embedders(), rt.reranker)
        out = await ops.answer_start(rt, eng, args.query, "cli")
        print("── extractive ──")
        print(out["extractive"])
        print("── sources ──")
        for s in out["sources"]:
            print(f"  [S{s['n']}] {s['path']}#{s['anchor']}  {s['status']}")
        if out["status"] == "pending":
            print("── generated ──")

            async def show(payload: str) -> None:
                pass
            res = await ops.generate(rt, out["answer_id"], None)
            async with rt.pool.acquire() as conn:
                row = await conn.fetchrow("SELECT text, status, unsupported FROM ledger.answer WHERE id=$1",
                                          out["answer_id"])
            print(row["text"])
            print(f"── {row['status']} (support {res.get('support_ratio')}) ──")
            for u in row["unsupported"]:
                print(f"  ! {u}")
        else:
            print(f"── {out['status']} ──")
    finally:
        await rt.close()
    return 0


async def cmd_spaces(args) -> int:
    from zara.index import embed as E
    rt = await _rt()
    try:
        async with rt.pool.acquire() as conn:
            if args.action == "activate":
                await E.activate(conn, args.key)
                await rt.events.publish("embed.space.activated", {"space": args.key})
                print(f"{args.key} is now the active space")
            rows = await conn.fetch("SELECT key, provider, model, dims, state, created_at, activated_at "
                                    "FROM ledger.embed_space ORDER BY key")
            for r in rows:
                backlog = await E.backlog_count(conn, r["key"])
                print(f"{r['state']:9} {r['key']:30} {r['provider']:10} {r['dims']:5}d  backlog {backlog}")
    finally:
        await rt.close()
    return 0


async def cmd_eval(args) -> int:
    from zara.evals import run_eval
    rt = await _rt()
    try:
        rs = set(args.retrievers.split(",")) if args.retrievers else None
        out = await run_eval(rt, split=args.split, space=args.space, retrievers=rs,
                             use_rerank=not args.no_rerank, record=not args.no_record)
        _print(out["metrics"])
        if args.worst:
            for w in out["worst"]:
                print(f"  {w['id']} mrr={w['mrr']:.2f} top={w['top'][:3]}")
    finally:
        await rt.close()
    return 0


async def cmd_models(args) -> int:
    """Exercise every configured binding before anything depends on it."""
    rt = Runtime(name="probe")
    import time
    for s in rt.cfg.spaces:
        t = time.perf_counter()
        try:
            v = await rt.embedder(s.id).embed_query("where does postgres live")
            print(f"embed   {s.id:30} ok   {len(v)}d  {int((time.perf_counter() - t) * 1000)} ms")
        except Exception as exc:  # noqa: BLE001
            print(f"embed   {s.id:30} FAIL {exc!r}"[:200])
    if rt.reranker is not None:
        t = time.perf_counter()
        try:
            sc = await rt.reranker.rerank("where does postgres live",
                                          ["PostgreSQL 18 runs on CT 201", "Caddy fronts every name"])
            print(f"rerank  {rt.cfg.rerank.model:30} ok   {['%.2f' % x for x in sc]}  "
                  f"{int((time.perf_counter() - t) * 1000)} ms")
        except Exception as exc:  # noqa: BLE001
            print(f"rerank  {rt.cfg.rerank.model:30} FAIL {exc!r}"[:200])
    else:
        print("rerank  none")
    if rt.chat is not None:
        t = time.perf_counter()
        first = None
        text = ""
        try:
            async for piece in rt.chat.stream([{"role": "user", "content": "Reply with the single word: ready"}]):
                if first is None:
                    first = int((time.perf_counter() - t) * 1000)
                text += piece
            total = time.perf_counter() - t
            print(f"chat    {rt.cfg.chat.model:30} ok   first token {first} ms, {len(text)} chars "
                  f"in {total:.1f} s: {text.strip()[:40]!r}")
        except Exception as exc:  # noqa: BLE001
            print(f"chat    {rt.cfg.chat.model:30} FAIL {exc!r}"[:200])
    else:
        print("chat    none -- answers are extractive")
    return 0


async def cmd_report(args) -> int:
    from zara import literals
    rt = await _rt()
    try:
        async with rt.pool.acquire() as conn:
            rows = await conn.fetch(
                """SELECT d.path, string_agg(c.content, ' ') AS text FROM zara.doc d
                   JOIN zara.chunk c ON c.doc_id=d.id
                   WHERE d.deleted_at IS NULL AND d.freshness='never' AND d.kind='markdown'
                   GROUP BY d.path ORDER BY d.path""")
        print("documents that carry what rots (addresses, versions, percentages, paths) and still say `never`:")
        for r in rows:
            lits = literals.extract(r["text"])
            n = {k: sum(1 for l in lits if l.kind == k) for k in ("ip", "version", "path")}
            pct = len([x for x in literals.numbers(r["text"]) if x.endswith("%")])
            score = n["ip"] + n["version"] + pct
            if score >= 5:
                print(f"  {score:4}  {r['path']:48} ips {n['ip']:3} versions {n['version']:3} percentages {pct:3}")
    finally:
        await rt.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="zara", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("db"); s.add_argument("action", choices=["migrate", "check"])
    s = sub.add_parser("ingest"); s.add_argument("--source"); s.add_argument("--full", action="store_true")
    s.add_argument("--no-site", action="store_true"); s.add_argument("--force-tombstones", action="store_true")
    s.add_argument("--embed", action="store_true", help="drain the embedding backlog afterwards")
    s = sub.add_parser("embed"); s.add_argument("--space")
    for name in ("graph", "site", "staleness"):
        sub.add_parser(name)
    s = sub.add_parser("search"); s.add_argument("query"); s.add_argument("-k", type=int, default=10)
    s.add_argument("--json", action="store_true"); s.add_argument("--retrievers")
    s.add_argument("--no-rerank", action="store_true")
    s.add_argument("--history", action="store_true", default=None)
    s = sub.add_parser("ask"); s.add_argument("query")
    s = sub.add_parser("spaces"); s.add_argument("action", choices=["list", "activate"]); s.add_argument("key", nargs="?")
    s = sub.add_parser("eval"); s.add_argument("--split", default="dev"); s.add_argument("--space")
    s.add_argument("--retrievers"); s.add_argument("--no-rerank", action="store_true")
    s.add_argument("--no-record", action="store_true"); s.add_argument("--worst", action="store_true")
    s = sub.add_parser("models"); s.add_argument("action", choices=["probe"])
    s = sub.add_parser("report"); s.add_argument("what", choices=["freshness"])
    sub.add_parser("serve"); s = sub.add_parser("worker"); s.add_argument("pool", nargs="?", default="main")
    sub.add_parser("watch")
    args = p.parse_args(argv)

    if args.cmd == "serve":
        from zara.api.app import main as serve
        serve(); return 0
    if args.cmd == "worker":
        sys.argv = [sys.argv[0], args.pool]
        from zara.hatchet_app.worker import main as worker
        worker(); return 0
    if args.cmd == "watch":
        from zara.watch import main as watch
        watch(); return 0
    handlers = {"db": cmd_db, "ingest": cmd_ingest, "embed": cmd_embed, "graph": cmd_simple,
                "site": cmd_simple, "staleness": cmd_simple, "search": cmd_search, "ask": cmd_ask,
                "spaces": cmd_spaces, "eval": cmd_eval, "models": cmd_models, "report": cmd_report}
    return asyncio.run(handlers[args.cmd](args))


if __name__ == "__main__":
    sys.exit(main())
