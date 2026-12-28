// A disposable PostgreSQL 18 with pgvector and pg_trgm, compiled to WebAssembly
// (PGlite, Apache-2.0 / PostgreSQL licence), served on 127.0.0.1 over the
// ordinary wire protocol. For developing and testing on a box with no Postgres
// and no Docker. See README.md for its two quirks.
import { PGlite } from '@electric-sql/pglite'
import { vector } from '@electric-sql/pglite-pgvector'
import { pg_trgm } from '@electric-sql/pglite/contrib/pg_trgm'
import { PGLiteSocketServer } from '@electric-sql/pglite-socket'

const port = Number(process.env.PORT || 5439)
// DATA_DIR=/some/dir keeps the database across restarts; the default is memory.
const db = await PGlite.create({ dataDir: process.env.DATA_DIR || 'memory://', extensions: { vector, pg_trgm } })
await db.exec('CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_trgm;')
const r = await db.query('select version()')
console.log(r.rows[0].version)
const server = new PGLiteSocketServer({ db, port, host: '127.0.0.1', maxConnections: 8 })
await server.start()
console.log(`listening on 127.0.0.1:${port}`)
const stop = async () => { await server.stop(); await db.close(); process.exit(0) }
process.on('SIGTERM', stop)
process.on('SIGINT', stop)
