import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { createHash, webcrypto } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import ts from 'typescript'

globalThis.crypto ??= webcrypto
const digest = await readFile(new URL('../src/utils/submissionDigest.ts', import.meta.url), 'utf8')
const source = digest + '\n' + (await readFile(new URL('../src/utils/batchSubmission.ts', import.meta.url), 'utf8')).replace("import { submissionDigest } from './submissionDigest'", '')
const js = ts.transpileModule(source, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 } }).outputText
const m = await import('data:text/javascript;base64,' + Buffer.from(js).toString('base64'))
const memory = () => { const rows = new Map(); return { rows, getItem: k => rows.get(k) ?? null, setItem: (k,v) => rows.set(k,v), removeItem: k => rows.delete(k) } }
const payload = () => ({ name: 'stable name', source: 'manual', engine: 'netmiko', items: [{ device_id: 3, config_content: 'sysname Example' }] })

test('lost reply and reload retain one key, immutable payload, and no raw configuration in storage', async () => {
  const storage = memory(), input = payload()
  const first = await m.prepareBatchSubmission('1:alice', input, null, storage)
  input.items[0].config_content = 'edited'
  assert.equal(first.payload.items[0].config_content, 'sysname Example')
  const restored = m.readBatchSubmission('1:alice', storage)
  const retry = await m.prepareBatchSubmission('1:alice', payload(), restored, storage)
  assert.equal(first.key, retry.key)
  assert.doesNotMatch([...storage.rows.values()].join(''), /sysname|Example|stable name/)
  assert.equal(m.readBatchSubmission('2:bob', storage), null)
})

test('changed content and owner cannot reuse an unresolved receipt', async () => {
  const storage = memory(), first = await m.prepareBatchSubmission('1:alice', payload(), null, storage)
  const restored = m.readBatchSubmission('1:alice', storage)
  await assert.rejects(m.prepareBatchSubmission('1:alice', { ...payload(), name: 'edited' }, restored, storage), /不同|原提交/)
  await assert.rejects(m.prepareBatchSubmission('2:bob', payload(), first, storage), /账号/)
  m.clearBatchSubmission('1:alice', 'wrong-key', storage)
  assert.equal(m.readBatchSubmission('1:alice', storage).key, first.key)
  m.clearBatchSubmission('1:alice', first.key, storage)
  assert.equal(m.readBatchSubmission('1:alice', storage), null)
})

test('old receipt never expires into permission to create a new batch', async () => {
  const storage = memory(), first = await m.prepareBatchSubmission('1:alice', payload(), null, storage)
  const key = [...storage.rows.keys()][0], receipt = JSON.parse(storage.getItem(key))
  receipt.createdAt = 1
  storage.setItem(key, JSON.stringify(receipt))
  assert.equal(m.readBatchSubmission('1:alice', storage).key, first.key)
  storage.setItem(key, '{')
  assert.throws(() => m.readBatchSubmission('1:alice', storage), /记录|核对/)
})

test('receipt must be durable before a caller may send the request', async () => {
  const storage = { getItem: () => null, setItem: () => { throw new Error('storage unavailable') } }
  await assert.rejects(m.prepareBatchSubmission('1:alice', payload(), null, storage), /storage unavailable/)
})

test('LAN HTTP digest and random IDs do not require SubtleCrypto or randomUUID', async () => {
  for (const text of ['', 'abc', '配置与 emoji 🔧', 'x'.repeat(55), 'x'.repeat(56), 'x'.repeat(64), 'x'.repeat(100000)]) {
    assert.equal(m.submissionDigest(text), createHash('sha256').update(text).digest('hex'))
  }
  const original = Object.getOwnPropertyDescriptor(globalThis, 'crypto')
  Object.defineProperty(globalThis, 'crypto', {value:{getRandomValues:webcrypto.getRandomValues.bind(webcrypto)}, configurable:true})
  try {
    const storage=memory(), first=await m.prepareBatchSubmission('1:alice',payload(),null,storage)
    assert.match(first.key,/^[a-f0-9]{32}$/)
    assert.equal((await m.prepareBatchSubmission('1:alice',payload(),m.readBatchSubmission('1:alice',storage),storage)).key,first.key)
    m.archiveBatchSubmission('1:alice', first.key, storage)
    assert.equal(m.readBatchSubmission('1:alice',storage),null)
    assert.match([...storage.rows.values()].join(''),new RegExp(first.key))
    assert.doesNotMatch([...storage.rows.values()].join(''),/sysname|Example/)
  } finally { Object.defineProperty(globalThis,'crypto',original) }
})
