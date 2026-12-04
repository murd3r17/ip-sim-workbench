import { randomBytes } from 'node:crypto'
import { expect, test, type Page, type WebSocket } from '@playwright/test'
import { ADMIN_PASSWORD, ADMIN_USER, ensureCopilotClosed, guardFrontendOrSkip } from './helpers'

test.beforeEach(async () => { await guardFrontendOrSkip() })

const publicPages = [
  ['/dashboard', '工作台'], ['/devices', '设备'], ['/topology', '拓扑'],
  ['/webssh', '终端'], ['/knowledge', '知识库'], ['/deploy', '配置下发'],
  ['/approvals', '变更审批'], ['/config-versions', '配置版本'],
  ['/monitor', '监控'], ['/alarms', '告警'], ['/training', '实训'],
] as const
const adminPages = [
  ['/environments', '环境映射'], ['/system/accounts', '账号管理'], ['/system/info', '系统信息'], ['/system/config', '系统配置'],
  ['/system/audit', '审计日志'], ['/system/tasks', '后台任务'], ['/system/logs', '日志文件'],
] as const

async function login(page: Page, username = ADMIN_USER, password = ADMIN_PASSWORD) {
  expect(process.env.E2E_PROFILE, 'Use the isolated delivery browser runner').toBe('minimal')
  expect(process.env.E2E_ROOT_FINGERPRINT).toMatch(/^[a-f0-9]{64}$/)
  expect(password, 'Use a fresh disposable minimal instance with explicit credentials').toBeTruthy()
  await page.goto('/login')
  await page.getByPlaceholder('用户名', { exact: true }).fill(username)
  await page.getByPlaceholder('密码', { exact: true }).fill(password)
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page).toHaveURL(/\/dashboard$/)
  const identity = await page.request.get('/api/v1/system/runtime-identity', { headers: await sessionHeaders(page) })
  expect(identity.ok()).toBeTruthy()
  expect(await identity.json()).toMatchObject({ root_fingerprint: process.env.E2E_ROOT_FINGERPRINT, device_mode: 'sim', deploy_simulate_only: true })
  await ensureCopilotClosed(page)
}

async function sessionHeaders(page: Page) {
  const origin = new URL(page.url()).origin
  const response = await page.request.get(origin + '/api/v1/auth/session')
  expect(response.ok()).toBeTruthy()
  const session = await response.json()
  expect(session.csrf_token).toBeTruthy()
  return { Origin: origin, 'X-Workbench-CSRF': session.csrf_token, 'X-Workbench-Session': session.session_id }
}

async function closeActivePatrols(page: Page) {
  const headers = await sessionHeaders(page)
  const labs = await (await page.request.get('/api/v1/training/labs', { headers })).json()
  const lab = labs.find((item: { title: string }) => item.title === '模拟网络巡检实训')
  const sessions = await (await page.request.get('/api/v1/training/sessions?status=in_progress', { headers })).json()
  for (const row of sessions.filter((item: { lab_id: number }) => item.lab_id === lab.id)) {
    expect((await page.request.post(`/api/v1/training/sessions/${row.id}/abandon`, { headers })).ok()).toBeTruthy()
  }
}

test('管理员可从导航打开 V7 的 18 个页面', async ({ page }) => {
  await login(page)
  await expect(page.locator('#main-content')).toBeVisible()
  for (const [path, label] of [...publicPages, ...adminPages]) {
    if (path.startsWith('/system') && !(await page.getByRole('menuitem', { name: label, exact: true }).isVisible())) {
      await page.getByText('系统管理', { exact: true }).click()
    }
    await page.getByRole('menuitem', { name: label, exact: true }).click()
    await expect(page).toHaveURL(new RegExp(path + '$'))
    await expect(page.locator('#main-content > *').first()).toBeVisible()
  }
})

test('普通学员保留 11 个入口，管理路由和接口均拒绝访问', async ({ page, browser }) => {
  await login(page)
  const username = 'e07-learner-' + randomBytes(4).toString('hex')
  // Guarantee all required character classes in the disposable password.
  const password = 'Qa4-' + randomBytes(24).toString('base64url')
  const create = await page.request.post('/api/v1/auth/users', {
    headers: await sessionHeaders(page), data: { username, password, role: 'user' },
  })
  expect(create.status(), '创建普通学员账号').toBe(200)
  const context = await browser.newContext()
  try {
    const learner = await context.newPage()
    // The browser fixture's separate context needs an explicit origin.
    const origin = new URL(page.url()).origin
    await learner.goto(origin + '/login')
    await learner.getByPlaceholder('用户名', { exact: true }).fill(username)
    await learner.getByPlaceholder('密码', { exact: true }).fill(password)
    await learner.getByRole('button', { name: '登录', exact: true }).click()
    await expect(learner).toHaveURL(/\/dashboard$/)
    await ensureCopilotClosed(learner)
    await expect(learner.getByRole('status', { name: '设备接入模式' })).toContainText('模拟演练')
    for (const [path, label] of publicPages) {
      await learner.getByRole('menuitem', { name: label, exact: true }).click()
      await expect(learner).toHaveURL(new RegExp(path + '$'))
    }
    for (const [path] of adminPages) {
      await learner.goto(origin + path)
      await expect(learner).toHaveURL(/\/dashboard\?access=denied$/)
    }
    const headers = await sessionHeaders(learner)
    for (const path of ['/system/info', '/system/config', '/system/audit-logs', '/system/tasks', '/system/logs']) {
      const response = await learner.request.get(origin + '/api/v1' + path, { headers })
      expect(response.status(), path).toBe(403)
    }
    const mappingRead = await learner.request.get(origin + '/api/v1/trust/environments', { headers })
    expect(mappingRead.ok()).toBeTruthy()
  } finally {
    await context.close()
  }
})

test('设备列表遇到 503 可重试，恢复后可采集只读事实', async ({ page }) => {
  await login(page)
  let fail = true
  await page.route(/\/api\/v1\/devices(?:\?|$)/, route => fail
    ? route.fulfill({ status: 503, json: { detail: 'E07 controlled device-list outage' } })
    : route.continue())
  await page.getByRole('menuitem', { name: '设备', exact: true }).click()
  const retry = page.getByRole('button', { name: '重试设备列表' })
  await expect(retry).toBeVisible()
  fail = false
  await retry.click()
  const row = page.getByRole('row').filter({ hasText: 'R-1' }).first()
  await row.getByRole('button', { name: '只读观察', exact: true }).click()
  const drawer = page.locator('.el-drawer').filter({ hasText: '只读观察' })
  await drawer.getByRole('button', { name: '采集只读事实' }).click()
  await expect(drawer.locator('.obs-result')).toContainText('工作台采集')
  await expect(drawer.locator('.obs-result')).toContainText('输出完整')
})

test('首页展示只读拓扑全局，同一拓扑的详情页可检查链路和打开终端', async ({ page }) => {
  await login(page)
  const overview = page.getByRole('region', { name: '网络拓扑', exact: true })
  await expect(overview.locator('.canvas-node')).toHaveCount(6)
  await expect(overview.locator('.canvas-edge')).toHaveCount(5)
  await expect(overview.getByRole('button')).toHaveCount(0)
  const detailLink = overview.getByRole('link', { name: '打开拓扑页' })
  await expect(detailLink).toHaveAttribute('href', /^\/topology\?topology_id=\d+$/)
  await detailLink.click()
  const canvas = page.getByRole('region', { name: '拓扑画布' })
  await expect(canvas.locator('.canvas-node')).toHaveCount(6)
  await expect(canvas.locator('.canvas-edge')).toHaveCount(5)
  await canvas.getByRole('button', { name: '适应画布' }).click()
  await canvas.getByRole('checkbox', { name: '接口标签' }).check()
  await expect(canvas.locator('.edge-label text').first()).toBeVisible()
  await canvas.locator('.canvas-edge').first().press('Enter')
  await expect(canvas.locator('.link-detail')).toContainText('链路详情')
  await canvas.getByRole('button', { name: /^R-1，/ }).press('Enter')
  await expect(page.getByRole('button', { name: '开终端', exact: true })).toBeVisible()
})

test('知识库目录可打开当前教材资料', async ({ page }) => {
  await login(page)
  const response = await page.request.get('/api/v1/ai/knowledge/catalog')
  expect(response.ok()).toBeTruthy()
  const catalog = await response.json()
  const loadedCount = catalog.active_edition
    ? `${catalog.documents.filter((document: { catalog_kind?: string }) => document.catalog_kind === 'chapter').length} 个教材章节`
    : `${catalog.count} 篇资料`
  await page.getByRole('menuitem', { name: '知识库', exact: true }).click()
  await expect(page.locator('.knowledge-health')).toContainText(loadedCount)
  const readingAction = catalog.active_edition ? '阅读正文' : '查看随包整理稿'
  await page.getByRole('button', { name: readingAction, exact: true }).first().click()
  const reader = page.getByRole('dialog', { name: catalog.active_edition ? '教材正文' : '随包整理稿', exact: true })
  await expect(reader.locator('.reader-body')).toBeVisible()
  if (!catalog.active_edition) {
    await expect(reader.getByText(/没有已核对的原书 PDF 页位/)).toBeVisible()
    await expect(reader.getByText('原教材页位', { exact: true })).toHaveCount(0)
  }
  await reader.getByRole('button', { name: '返回原页面', exact: true }).click()
  await expect(reader).not.toBeVisible()
})

test('最小模式健康和教材检索能指导下一步', async ({ page }) => {
  await login(page)
  const health = await page.request.get('/api/v1/health')
  expect(health.ok()).toBeTruthy()
  const body = await health.json()
  expect(body).toMatchObject({
    status: 'healthy', ready: true, profile: 'minimal',
    components: { database: { backend: 'sqlite', status: 'healthy' }, llm: { status: 'disabled' } },
  })
  expect(body.components).not.toHaveProperty('mysql')
  expect((await page.request.get('/docs')).status()).toBe(404)
  const response = await page.request.get('/api/v1/ai/knowledge/catalog')
  expect(response.ok()).toBeTruthy()
  const catalog = await response.json()
  await page.getByRole('menuitem', { name: '知识库', exact: true }).click()
  await page.getByRole('tab', { name: '检索资料' }).click()
  const searchInput = page.getByRole('textbox', { name: '检索关键词' })
  if (!catalog.active_edition) {
    await expect(page.locator('.knowledge-view').getByText(/本机未挂载原书 PDF/).filter({ visible: true })).toBeVisible()
    await expect(searchInput).toHaveAttribute('placeholder', /输入章名、关键词或问题/)
    await expect(page.getByText('原书原句', { exact: true })).toHaveCount(0)
  }
  await searchInput.fill('OSPF')
  await page.getByRole('button', { name: '检索', exact: true }).click()
  const firstResult = page.locator('.search-result').first()
  await expect(firstResult.locator('header')).toContainText('OSPF')
  await expect(firstResult.locator('.search-excerpt')).toContainText(/链路状态|SPF.{0,12}链路成本/)
  await firstResult.getByRole('button', { name: '片段详情' }).click()
  const details = page.getByRole('dialog', { name: '检索片段' })
  await details.getByRole('button', { name: catalog.active_edition ? '阅读同版正文' : '查看随包整理稿', exact: true }).click()
  const reader = page.getByRole('dialog', { name: catalog.active_edition ? '教材正文' : '随包整理稿', exact: true })
  await expect(reader.getByRole('heading', { name: /OSPF/ }).first()).toBeVisible()
})

test('浏览器凭据随服务器会话退出，刷新可以重新核对登录', async ({ page }) => {
  await login(page)
  const origin = new URL(page.url()).origin
  const cookies = await page.context().cookies(origin + '/api/v1')
  expect(cookies.some(cookie => cookie.name.startsWith('ip_sim_session_') && cookie.httpOnly)).toBeTruthy()
  expect(await page.evaluate(() => localStorage.getItem('token'))).toBeNull()
  const headers = await sessionHeaders(page)
  expect((await page.request.delete('/api/v1/auth/session', { headers: { Origin: origin } })).status()).toBe(403)
  const isLoginRedirect = (url: URL) => url.origin === origin && url.pathname === '/login'
    && url.searchParams.get('redirect') === '/dashboard'
    && !url.searchParams.has('unavailable')

  // Let an actual request from the mounted dashboard observe the revoked session.
  let releaseServices!: () => void
  const afterLogout = new Promise<void>(resolve => { releaseServices = resolve })
  await page.route('**/api/v1/dashboard/services', async route => {
    await afterLogout
    await route.continue()
  }, { times: 1 })
  try {
    await page.reload()
    await expect(page.locator('#main-content')).toBeVisible()
    expect((await page.request.delete('/api/v1/auth/session', { headers })).status()).toBe(204)
    expect((await page.request.get('/api/v1/dashboard/summary')).status()).toBe(401)
  } finally {
    releaseServices()
  }
  // Poll the committed address so an interrupted intermediate navigation does
  // not cause a navigation waiter to reject before the final page settles.
  await expect.poll(() => isLoginRedirect(new URL(page.url()))).toBe(true)

  // A fresh document exercises the route guard without competing with that redirect.
  const reopened = await page.context().newPage()
  await reopened.goto(origin + '/dashboard')
  await expect(reopened).toHaveURL(isLoginRedirect)
  await expect(reopened.getByRole('button', { name: '登录', exact: true })).toBeEnabled()
  await expect(reopened.locator('#main-content')).toBeHidden()
})

test('配置批次已创建但回包中断，刷新后只查询原提交且不重复创建', async ({ page }) => {
  await login(page)
  const headers = await sessionHeaders(page)
  const devices = await (await page.request.get('/api/v1/devices', { headers })).json()
  const device = devices.find((item: { status: string }) => item.status === 'online')
  expect(device).toBeTruthy()
  const name = 'e2e-lost-batch-' + randomBytes(5).toString('hex')
  let created: { id: number; items: { id: number }[] } | undefined
  let submissions = 0
  await page.route('**/api/v1/deploy/batches', async route => {
    if (route.request().method() !== 'POST') return route.continue()
    submissions++
    const body = route.request().postDataJSON()
    expect(body.idempotency_key).toMatch(/^[a-zA-Z0-9_-]{8,64}$/)
    const response = await route.fetch()
    expect(response.status()).toBe(200)
    created = await response.json()
    await route.abort('connectionfailed')
  })
  try {
    await page.goto(`/deploy?device_id=${device.id}`)
    await ensureCopilotClosed(page)
    await expect(page.locator('.deploy-form .el-select')).toContainText(device.hostname)
    await page.getByPlaceholder('输入本次配置任务名称').fill(name)
    await page.getByPlaceholder('输入VRP配置命令...').fill('sysname LostResponseProbe')
    await page.getByRole('button', { name: '提交待确认', exact: true }).click()
    await expect(page.getByRole('button', { name: '重试原提交', exact: true })).toBeEnabled()
    await expect(page.getByText(/草稿已保留/)).toBeVisible()
    expect(created?.id).toBeGreaterThan(0)
    await page.reload()
    await expect(page.getByRole('button', { name: '查询原提交', exact: true })).toBeEnabled()
    await page.getByRole('button', { name: '查询原提交', exact: true }).click()
    await expect(page.getByText(`原提交已确认：配置批次 #${created!.id}。当前草稿仍保留，再次提交会创建新批次。`)).toBeVisible()
    expect(submissions).toBe(1)
    const batches = await (await page.request.get('/api/v1/deploy/batches', { headers })).json()
    expect(batches.filter((item: { name: string }) => item.name === name)).toHaveLength(1)
  } finally {
    await page.unroute('**/api/v1/deploy/batches')
    for (const task of created?.items || []) {
      const cancelled = await page.request.post(`/api/v1/deploy/tasks/${task.id}/cancel`, { headers })
      expect(cancelled.ok()).toBeTruthy()
    }
  }
})

test('模拟配置任务确认后才能执行，报告说明为何没有设备回读', async ({ page }) => {
  await login(page)
  const headers = await sessionHeaders(page)
  const devices = await page.request.get('/api/v1/devices', { headers })
  expect(devices.ok()).toBeTruthy()
  const device = (await devices.json()).find((item: { hostname: string }) => item.hostname === 'R-1')
  expect(device).toBeTruthy()
  const queued = await page.request.post('/api/v1/deploy', { headers, data: {
    device_ids: [device.id], config_content: 'interface LoopBack0\n description E07_SIM_FIXTURE\nquit',
  } })
  expect(queued.ok()).toBeTruthy()
  await page.getByRole('menuitem', { name: '变更审批', exact: true }).click()
  const row = page.locator('.el-table__row').filter({ hasText: 'R-1' }).first()
  await expect(row.getByRole('button', { name: '执行', exact: true })).toHaveCount(0)
  await row.getByRole('button', { name: '确认变更', exact: true }).click()
  await row.getByRole('button', { name: '执行', exact: true }).click()
  await row.getByRole('button', { name: '确认演练结果', exact: true }).click()
  await expect(page.getByRole('dialog', { name: /验证报告/ })).toContainText('未回读（模拟模式）')
})

test('顶部实训入口打开同一会话并保留终端连接', async ({ page }) => {
  await login(page)
  await closeActivePatrols(page)
  await page.getByRole('menuitem', { name: '实训', exact: true }).click()
  const lab = page.getByRole('row').filter({ hasText: '模拟网络巡检实训' }).first()
  const started = page.waitForResponse(response => new URL(response.url()).pathname === '/api/v1/training/sessions'
    && response.request().method() === 'POST' && response.ok())
  await lab.getByRole('button', { name: '开始巡检', exact: true }).click()
  const { id } = await (await started).json()
  expect(Number(id)).toBeGreaterThan(0)
  const session = page.getByRole('dialog', { name: new RegExp(`实训会话 #${id} ·`) })
  await expect(session).toBeVisible()
  const note = '已核对模拟拓扑，下一步观察设备接口'
  const notes = session.getByPlaceholder('记录当前现象、判断和下一步。保存后刷新页面也能继续。')
  await notes.fill(note)
  await session.getByRole('button', { name: '保存笔记/步骤', exact: true }).click()
  await expect(session.getByText('已保存', { exact: true })).toBeVisible()
  await session.locator('button.el-dialog__headerbtn').click()
  await expect(session).not.toBeVisible()
  const resume = page.getByRole('button', { name: /^实训进行中/ })
  await resume.click()
  await expect(session).toBeVisible()
  await expect(page).toHaveURL(/\/training$/)
  await session.locator('button.el-dialog__headerbtn').click()
  await lab.getByRole('button', { name: '继续实训', exact: true }).click()
  await expect(session).toBeVisible()

  const sockets: WebSocket[] = []
  page.on('websocket', socket => {
    if (new URL(socket.url()).pathname.startsWith('/api/v1/ws/ssh/')) sockets.push(socket)
  })
  await session.getByRole('button', { name: '开终端', exact: true }).click()
  await page.getByRole('button', { name: '连接', exact: true }).click()
  const ready = page.getByRole('status').filter({ hasText: '终端已就绪' })
  await expect(ready).toBeVisible()
  const terminalUrl = page.url()
  const input = page.locator('.xterm-helper-textarea')
  await input.focus()
  await page.keyboard.type('display ')

  await resume.click()
  await expect(session).toBeVisible()
  await expect(page).toHaveURL(terminalUrl)
  await session.locator('button.el-dialog__headerbtn').click()
  await expect(session).not.toBeVisible()
  await expect(page).toHaveURL(terminalUrl)
  await expect(ready).toBeVisible()

  await input.focus()
  await page.keyboard.type('version')
  await page.keyboard.press('Enter')
  await expect(page.locator('.xterm-rows')).toContainText(/Versatile|VRP/)
  expect(sockets).toHaveLength(1)
  expect(sockets[0].isClosed()).toBeFalsy()

  const revisit = await page.context().newPage()
  try {
    await revisit.goto(`/training?session_id=${id}`)
    const savedSession = revisit.getByRole('dialog', { name: new RegExp(`实训会话 #${id} ·`) })
    await expect(savedSession.getByPlaceholder('记录当前现象、判断和下一步。保存后刷新页面也能继续。')).toHaveValue(note)
  } finally {
    await revisit.close()
  }
})

test('首页巡检保留设备、接口依据和模拟变更的同一任务', async ({ page }, testInfo) => {
  test.setTimeout(90_000)
  await login(page)
  const headers = await sessionHeaders(page)
  await closeActivePatrols(page)
  const devices = await (await page.request.get('/api/v1/devices', { headers })).json()
  const device = devices.find((item: { hostname: string }) => item.hostname === 'R-2')
  await page.getByRole('button', { name: '入门巡检', exact: true }).click()
  const started = page.waitForResponse(response => response.url().endsWith('/api/v1/training/sessions') &&
    response.request().method() === 'POST' && response.ok())
  await page.getByRole('button', { name: '开始巡检', exact: true }).last().click()
  const { id } = await (await started).json()
  const session = page.getByRole('dialog', { name: new RegExp(`实训会话 #${id} ·`) })
  await session.getByRole('button', { name: '去拓扑选设备' }).click()
  await expect(page).toHaveURL(/\/topology/)
  const node = page.getByText('R-2', { exact: true }).last()
  await node.click()
  await expect(page.getByText('已高亮 R-2，仍显示全部设备')).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('01-拓扑选中设备.png') })
  await page.getByRole('button', { name: '只读观察', exact: true }).click()
  const drawer = page.locator('.el-drawer')
  await expect(drawer).toContainText('只读观察 · R-2')
  await expect(drawer.getByRole('button', { name: '记入本次巡检', exact: true })).toHaveCount(0)
  const collected = page.waitForResponse(response => response.url().endsWith('/api/v1/trust/observations') &&
    response.request().method() === 'POST' && response.ok())
  await drawer.getByRole('button', { name: '采集只读事实' }).click()
  const observation = await (await collected).json()
  expect(observation.device_id).toBe(device.id)
  const evidence = drawer.getByRole('button', { name: '记入本次巡检', exact: true }).first()
  await evidence.click()
  await expect(drawer.getByRole('button', { name: '已记入' })).toBeDisabled()
  await page.screenshot({ path: testInfo.outputPath('02-接口观察已记入巡检.png') })
  await drawer.getByRole('button', { name: '返回实训写判断' }).click()
  const references = session.getByRole('region', { name: '已保存巡检依据' })
  await expect(references).toContainText(`观察 #${observation.id}`)
  await expect(references).toContainText('R-2')
  const notes = session.getByPlaceholder('记录当前现象、判断和下一步。保存后刷新页面也能继续。')
  await notes.fill('这次记录中可查看接口状态，业务可达性需单独验证。')
  await session.getByRole('button', { name: '保存笔记/步骤' }).click()
  await expect(session.getByText('已保存', { exact: true })).toBeVisible()
  const workspacePath = `/api/v1/training/sessions/${id}/workspace`
  const workspace = await (await page.request.get(workspacePath, { headers })).json()
  expect(workspace.references).toHaveLength(1)
  expect(workspace.references[0]).toMatchObject({ source_id: observation.id, device_id: device.id, time: observation.collected_at })
  const duplicate = await page.request.post(`${workspacePath}/references`, { headers, data: {
    kind: 'observation', source_id: observation.id, device_id: device.id, interface: workspace.references[0].interface, revision: workspace.revision,
  } })
  expect(await duplicate.json()).toMatchObject({ revision: workspace.revision })

  await session.getByRole('button', { name: '准备模拟变更' }).click()
  await expect(page.getByText(`本次模拟变更将关联巡检 #${id}。`)).toBeVisible()
  await page.getByPlaceholder('输入VRP配置命令...').fill('interface LoopBack0\n description PATROL_TEST\nquit')
  const queued = page.waitForResponse(response => response.url().endsWith('/api/v1/deploy/batches') &&
    response.request().method() === 'POST' && response.ok())
  await page.getByRole('button', { name: '提交待确认', exact: true }).click()
  const batch = await (await queued).json()
  const task = batch.items[0]
  const detail = page.getByRole('dialog', { name: `任务 #${task.id} 详情` })
  await expect(detail).toBeVisible()
  await detail.getByRole('button', { name: '确认变更', exact: true }).click()
  await detail.getByRole('button', { name: '执行', exact: true }).click()
  await detail.getByRole('button', { name: '确认演练结果', exact: true }).click()
  const report = page.getByRole('dialog', { name: new RegExp(`验证报告 · 任务 #${task.id}`) })
  await expect(report).toContainText('未回读（模拟模式）')
  await report.getByRole('button', { name: '记入本次巡检' }).click()
  await expect(report.getByRole('button', { name: '已记入' })).toBeDisabled()
  await report.getByRole('button', { name: '返回巡检' }).click()
  await expect(references).toContainText(`任务 #${task.id}`)
  await expect(references).toContainText('模拟已完成，未取得设备回读')
  const completed = page.waitForResponse(response => response.url().endsWith(`/training/sessions/${id}/complete`) && response.ok())
  await session.getByRole('button', { name: '结束实训', exact: true }).click()
  await page.getByRole('button', { name: '确定', exact: true }).click()
  await completed
  await expect(session).toBeHidden()
  await page.goto('/training')
  await page.getByRole('row').filter({ has: page.getByRole('cell', { name: String(id), exact: true }) })
    .getByRole('button', { name: '查看', exact: true }).click()
  await expect(notes).toHaveValue('这次记录中可查看接口状态，业务可达性需单独验证。')
  await references.getByRole('button', { name: '查看当时观察' }).click()
  const original = page.getByRole('dialog', { name: '当时的接口观察' })
  await expect(original).toContainText(`观察 #${observation.id}`)
  await page.screenshot({ path: testInfo.outputPath('03-历史打开当时观察.png') })
  await original.locator('button.el-dialog__headerbtn').click()
  const verifyWrites: string[] = []
  page.on('request', request => {
    if (request.method() === 'POST' && /\/deploy\/tasks\/.*\/(verify|execute|confirm)/.test(request.url())) verifyWrites.push(request.url())
  })
  await references.getByRole('button', { name: '查看当时任务' }).click()
  await expect(report).toContainText('未回读（模拟模式）')
  expect(verifyWrites).toHaveLength(0)
})

test('受控挂起的助手请求及时出现停止入口并可取消', async ({ page }) => {
  await login(page)
  await page.locator('.ai-toggle').click()
  const composer = page.locator('.copilot')
  let release!: () => void
  const hold = new Promise<void>(resolve => { release = resolve })
  await page.route('**/api/v1/ai/copilot/chat/stream', async route => {
    await hold
    await route.abort().catch(() => {})
  })
  try {
    await composer.locator('textarea').fill('E07 本地受控请求')
    await composer.getByRole('button', { name: '发送', exact: true }).click()
    await expect(composer.getByRole('button', { name: '停止', exact: true })).toBeVisible({ timeout: 1000 })
    await composer.getByRole('button', { name: '停止', exact: true }).click()
    await expect(composer.getByRole('button', { name: '发送', exact: true })).toBeVisible()
  } finally {
    release()
  }
})

test('未配置模型时可回读检索到的教材和资料正文', async ({ page }) => {
  await login(page)
  const response = await page.request.get('/api/v1/ai/knowledge/catalog')
  expect(response.ok()).toBeTruthy()
  const catalog = await response.json()
  await page.locator('.ai-toggle').click()
  const composer = page.locator('.copilot')
  await composer.locator('textarea').fill('请查本地教材，解释 OSPF 邻居的 Full 状态。')
  await composer.getByRole('button', { name: '发送', exact: true }).click()
  const answer = composer.locator('.msg.assistant').last()
  await expect(answer.getByText(/模型服务暂不可用，未完成对教材的归纳。/)).toBeVisible()
  const sources = answer.locator('details.sources')
  await sources.getByText(/^检索到的教材（[1-9]\d*）$/).click()
  await expect(sources.locator('.source-link').first()).toBeVisible()
  if (!catalog.active_edition) {
    await expect(answer.getByText(/当前未挂载原书 PDF/)).toBeVisible()
    await expect(sources.locator('.source-page')).toHaveCount(0)
  }
  await answer.getByRole('button', { name: '查看来源 1', exact: true }).click()
  const citation = page.getByRole('dialog', { name: '引用原文', exact: true })
  await expect(citation.getByText(/本次检索保存的片段/)).toBeVisible()
  await expect(citation.locator('.citation-body pre').first()).toHaveText(/\S+/)
  await expect(citation.getByText('该来源未附正文片段。', { exact: true })).toHaveCount(0)
  if (!catalog.active_edition) {
    await expect(citation.getByText(/随包整理稿，未核对原书 PDF 页位/)).toBeVisible()
    await expect(citation.locator('.source-page')).toHaveCount(0)
    await expect(citation.getByRole('button', { name: '阅读同版正文', exact: true })).toHaveCount(0)
  }
  await citation.getByRole('button', { name: catalog.active_edition ? '阅读同版正文' : '查看随包整理稿', exact: true }).click()
  const reader = page.getByRole('dialog', { name: catalog.active_edition ? '教材正文' : '随包整理稿', exact: true })
  await expect(reader.locator('.reader-body')).toBeVisible()
})

test('未配置模型的普通问答失败时没有资料引用', async ({ page }) => {
  await login(page)
  await page.locator('.ai-toggle').click()
  const composer = page.locator('.copilot')
  await composer.locator('textarea').fill('请把这句话改得更简洁：今天下午我们一起整理读书笔记。')
  await composer.getByRole('button', { name: '发送', exact: true }).click()
  const answer = composer.locator('.msg.assistant').last()
  await expect(answer.getByText(/模型服务初始化失败|模型服务暂不可用|未配置模型|模型尚未配置/).first()).toBeVisible()
  await expect(answer.locator('.source-link, .citation-inline')).toHaveCount(0)
  await expect(answer.getByText('已检索资料，正文没有引用检索片段。', { exact: true })).toHaveCount(0)
  await answer.getByRole('button', { name: '打开知识库', exact: true }).click()
  await expect(page.getByRole('textbox', { name: '筛选资料' })).toBeVisible()
})
