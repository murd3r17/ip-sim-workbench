import type { DeployBatchPayload } from '../api/deploy'
import { submissionDigest } from './submissionDigest'

export interface BatchSubmission {
  owner: string
  key: string
  inputHash: string
  createdAt: number
  generatedName?: string
  // Kept only in memory. Configurations, names and AI intent never enter the receipt.
  payload?: DeployBatchPayload
}

type Storage = Pick<globalThis.Storage, 'getItem' | 'setItem' | 'removeItem'>
const storageKey = (owner: string) => `workbench:batch-submission:${owner}`

export function readBatchSubmission(owner: string | null, storage: Storage = sessionStorage): BatchSubmission | null {
  if (!owner) return null
  const text = storage.getItem(storageKey(owner))
  if (!text) return null
  try {
    const value = JSON.parse(text)
    if (value.owner === owner && /^[a-zA-Z0-9_-]{8,64}$/.test(value.key) && /^[a-f0-9]{64}$/.test(value.inputHash) &&
      Number.isFinite(value.createdAt) && (value.generatedName === undefined || typeof value.generatedName === 'string')) {
      return { owner, key: value.key, inputHash: value.inputHash, createdAt: value.createdAt, generatedName: value.generatedName }
    }
  } catch { /* Never delete an uncertain receipt and implicitly create a new request. */ }
  throw new Error('提交恢复记录无法读取，请先到配置批次核对原提交。')
}

export async function prepareBatchSubmission(owner: string | null, payload: DeployBatchPayload,
  existing: BatchSubmission | null, storage: Storage = sessionStorage, generatedName?: string): Promise<BatchSubmission> {
  if (!owner || (existing && existing.owner !== owner)) throw new Error('账号已变化，不能复用原提交。')
  const snapshot = JSON.parse(JSON.stringify(payload)) as DeployBatchPayload
  const inputHash = submissionDigest(JSON.stringify(snapshot))
  if (existing && existing.inputHash !== inputHash) throw new Error('当前内容与原提交不同，请先查询原提交结果；不会把本次编辑当作重试。')
  // getRandomValues remains available on supported LAN HTTP browsers.
  const random = existing ? null : crypto.getRandomValues(new Uint8Array(16))
  const key = random ? [...random].map(value => value.toString(16).padStart(2, '0')).join('') : existing!.key
  const receipt: BatchSubmission = existing || { owner, key, inputHash, createdAt: Date.now(), generatedName }
  const { payload: _payload, ...durable } = receipt
  storage.setItem(storageKey(owner), JSON.stringify(durable))
  return { ...durable, payload: snapshot }
}

export function clearBatchSubmission(owner: string, key: string, storage: Storage = sessionStorage) {
  if (readBatchSubmission(owner, storage)?.key === key) storage.removeItem(storageKey(owner))
}

export function archiveBatchSubmission(owner: string, key: string, storage: Storage = sessionStorage) {
  const current = readBatchSubmission(owner, storage)
  if (!current || current.key !== key) throw new Error('提交记录已变化，请重新核对。')
  const historyKey = storageKey(owner) + ':history'
  const history = JSON.parse(storage.getItem(historyKey) || '[]') as { key: string; createdAt: number }[]
  if (!Array.isArray(history)) throw new Error('历史提交记录无法读取，不能清除原编号。')
  storage.setItem(historyKey, JSON.stringify([...history, { key: current.key, createdAt: current.createdAt }]))
  clearBatchSubmission(owner, key, storage)
}
