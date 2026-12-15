// One fresh SDK session for each phase. The caller owns the shared test runner.
import { readFileSync } from 'node:fs'
import { Client, CellsError, OutcomeUnknown, commandId } from '../../cells-mcp/sdk/node/index.js'

const { config, op, args } = JSON.parse(readFileSync(0, 'utf8'))
const client = await Client.connect({ ...config, timeoutMs: 55000 })

async function exercise() {
  switch (op) {
    case 'list': return client.listCells(args.key)
    case 'recover': return client.recover(args.key)
    case 'status': return client.status(args.id)
    case 'preview': return client.preview()
    case 'events': return client.readEvents(args)
    case 'subscribe': {
      const pages = []
      for await (const page of client.subscribeEvents({ ...args, maxPages: 2 })) pages.push(page)
      return pages
    }
    case 'create': return client.create(args.key, { arch: args.arch ?? 'arm64' })
    case 'exec': return client.exec(args.cell, args.command, { commandId: commandId() })
    case 'upload': return client.upload(args.cell, args.name, args.data, { commandId: commandId() })
    case 'download': return client.download(args.cell, args.name)
    case 'stop': return client.stop(args.cell)
    case 'start': return client.start(args.cell)
    case 'delete': return client.delete(args.cell)
    default: throw new Error('Unknown test operation')
  }
}

try {
  console.log(JSON.stringify(await exercise()))
} catch (e) {
  if (!(e instanceof CellsError)) throw e
  console.log(JSON.stringify({ error: e.kind, unknown: e instanceof OutcomeUnknown, reference: e.reference }))
} finally {
  await client.close()
}
