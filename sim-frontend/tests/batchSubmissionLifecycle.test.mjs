import assert from 'node:assert/strict'
import { Buffer } from 'node:buffer'
import { webcrypto } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { setImmediate } from 'node:timers/promises'
import test from 'node:test'
import ts from 'typescript'

globalThis.crypto ??= webcrypto
const digest = await readFile(new URL('../src/utils/submissionDigest.ts', import.meta.url), 'utf8')
const utility = digest + '\n' + (await readFile(new URL('../src/utils/batchSubmission.ts', import.meta.url), 'utf8')).replace("import { submissionDigest } from './submissionDigest'", '')
const compile = text => ts.transpileModule(text, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ES2022 } }).outputText
const submission = await import('data:text/javascript;base64,' + Buffer.from(compile(utility)).toString('base64'))
const vue = await readFile(new URL('../src/views/deploy/DeployCenterView.vue', import.meta.url), 'utf8')
const ast = ts.createSourceFile('view.ts', vue.match(/<script setup lang="ts">([\s\S]*?)<\/script>/)[1], ts.ScriptTarget.Latest, true, ts.ScriptKind.TS)
const handler = ast.statements.find(n => ts.isVariableStatement(n) && n.declarationList.declarations.some(d => d.name.getText(ast) === 'handleDeploy'))
const restart = ast.statements.find(n => ts.isFunctionDeclaration(n) && n.name?.text === 'startNewSubmission')
const code = compile(handler.getText(ast) + '\n' + restart.getText(ast))
const deferred = () => { let resolve, reject; const promise = new Promise((a,b) => {resolve=a; reject=b}); return {promise,resolve,reject} }
const result = {id:44,items:[{id:55,device_id:3}]}

function harness() {
  let owner = '1:alice', revision = 1
  const rows = new Map(), posts = [], reads = [], messages = [], navigations = [], confirmations = []
  const sessionStorage = { getItem:k => rows.get(k) ?? null, setItem:(k,v) => rows.set(k,v), removeItem:k => rows.delete(k) }
  const draft = { form:{ name:'original', device_ids:[3],config_content:'sysname A',engine:'netmiko' }, intent:'',submitting:false,submitError:'' }
  const refs = { pendingSubmission:{value:null}, recoveredBatch:{value:null}, submissionRejected:{value:false}, submissionStorageError:{value:''}, patrolSession:{value:undefined}, activeTab:{value:'deploy'}, aiGenerateResult:{value:null}, aiReviewResult:{value:null} }
  const drafts = {deploy:draft}
  const deps = { ...refs, drafts, sessionStorage, draftOwner:owner,
    currentDraftOwner:() => owner, browserSessionRevision:() => revision, route:{fullPath:'/deploy'},
    router:{currentRoute:{value:{fullPath:'/deploy'}}, push:async p => navigations.push(p)}, viewActive:true,
    recoverDeployBatch:key => { const d=deferred();reads.push({...d,key});return d.promise },
    createDeployBatch:payload => { const d=deferred();posts.push({...d,payload});return d.promise },
    prepareBatchSubmission:submission.prepareBatchSubmission,
    clearBatchSubmission:(o,k) => submission.clearBatchSubmission(o,k,sessionStorage),
    archiveBatchSubmission:(o,k) => submission.archiveBatchSubmission(o,k,sessionStorage),
    ElMessageBox:{confirm:() => {const d=deferred();confirmations.push(d);return d.promise}},notifyRequestError(){},
    requestErrorMessage:(e,f) => e.message || f, readSavedDeployDraft:() => null,deployDraftMatches:() => false,forgetLocalDraft(){},
    ElMessage:{success:message => messages.push(message)},emptyDeployDraft:() => ({form:{},intent:''}),loadTasks() {},
  }
  const methods = new Function(...Object.keys(deps), 'let submittedDraft=null;'+code+';return {run:handleDeploy,startNewSubmission}')(...Object.values(deps))
  return {...refs,...methods,draft,drafts,posts,reads,messages,navigations,rows,sessionStorage,confirmations,
    switchAccount:() => {owner='2:bob';revision++},reloadReceipt:() => {refs.pendingSubmission.value=submission.readBatchSubmission(owner,sessionStorage)}}
}
async function waitPost(h,count=1) { for(let i=0;i<100 && h.posts.length<count;i++) await setImmediate();assert.equal(h.posts.length,count) }

test('lost reply retries the frozen submission, not edits made while waiting', async () => {
  const h=harness(), first=h.run(false);await waitPost(h)
  const key=h.posts[0].payload.idempotency_key
  h.draft.form.config_content='sysname Edited'
  h.posts[0].reject(new Error('connection lost'));await first
  assert.equal(h.pendingSubmission.value.key,key)
  const retry=h.run(false);h.reads[0].reject({response:{status:404}});await waitPost(h,2)
  assert.deepEqual(h.posts[1].payload,h.posts[0].payload)
  h.posts[1].resolve(result);await retry
  assert.equal(h.draft.form.config_content,'sysname Edited')
  assert.equal(h.pendingSubmission.value,null);assert.equal(h.recoveredBatch.value.id,44)
  assert.deepEqual(h.navigations,[])
})

test('reload recovery is read-only, and double clicks cannot send a second request', async () => {
  const h=harness(), first=h.run(false);await waitPost(h)
  await h.run(false);assert.equal(h.posts.length,1)
  h.posts[0].reject(new Error('timeout'));await first;h.reloadReceipt()
  const recovery=h.run(true);h.reads[0].resolve(result);await recovery
  assert.equal(h.posts.length,1);assert.equal(h.pendingSubmission.value,null)
})

test('an old-account completion never clears receipt or navigates the new account', async () => {
  const h=harness(), first=h.run(false);await waitPost(h)
  h.switchAccount();h.posts[0].resolve(result);await first
  assert.equal(h.rows.size,1);assert.equal(h.pendingSubmission.value!==null,true)
  assert.equal(h.draft.form.config_content,'sysname A');assert.deepEqual(h.navigations,[])
  assert.deepEqual(h.messages,[])
})

test('explicit validation rejection allows editing while timeout retains the key', async () => {
  const h=harness(), first=h.run(false);await waitPost(h)
  h.posts[0].reject({response:{status:422},message:'invalid'});await first
  assert.equal(h.pendingSubmission.value,null);assert.equal(h.rows.size,0)
  h.draft.form.config_content='sysname B';const next=h.run(false);await waitPost(h,2)
  assert.notEqual(h.posts[0].payload.idempotency_key,h.posts[1].payload.idempotency_key)
  h.posts[1].reject(new Error('timeout'));await next;assert.equal(h.rows.size,1)
})

test('LAN HTTP can submit and deterministic authorization rejection preserves the receipt for explicit review', async () => {
  const original=Object.getOwnPropertyDescriptor(globalThis,'crypto')
  Object.defineProperty(globalThis,'crypto',{value:{getRandomValues:webcrypto.getRandomValues.bind(webcrypto)},configurable:true})
  try {
    const h=harness(), first=h.run(false);await waitPost(h)
    h.posts[0].reject({response:{status:403},message:'authority changed'});await first
    assert.equal(h.submissionRejected.value,true);assert.equal(h.rows.size,1)
    assert.equal(h.pendingSubmission.value.key,h.posts[0].payload.idempotency_key)
  } finally {Object.defineProperty(globalThis,'crypto',original)}
})

test('a new intent requires explicit confirmation, archives the old key and sends nothing by itself', async () => {
  const h=harness(), first=h.run(false);await waitPost(h)
  const key=h.posts[0].payload.idempotency_key
  h.posts[0].reject({response:{status:409},message:'conflict'});await first
  const declined=h.startNewSubmission();h.confirmations[0].reject('cancel');await declined
  assert.equal(h.pendingSubmission.value.key,key)
  const approved=h.startNewSubmission();h.confirmations[1].resolve();await approved
  assert.equal(h.pendingSubmission.value,null);assert.equal(h.posts.length,1)
  assert.match([...h.rows.values()].join(''),new RegExp(key))
  const next=h.run(false);await waitPost(h,2)
  assert.notEqual(h.posts[1].payload.idempotency_key,key)
  h.posts[1].reject(new Error('timeout'));await next
})
