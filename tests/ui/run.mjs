// Smoke test of the Accounts page (desktop/plugin.js) in jsdom: every tab, dialog and button.
// Backend calls are answered from fixtures.json and canned replies; nothing reaches Hermes or a provider.
//
//   node tests/ui/run.mjs        (uses React, jsdom and Testing Library from ~/.hermes/hermes-agent/node_modules)
import fs from 'node:fs'
import { fileURLToPath } from 'node:url'

import { NM, require } from './env.mjs'

const { JSDOM } = require('jsdom')
const dom = new JSDOM('<!doctype html><html><head></head><body></body></html>', { url: 'http://localhost/' })
for (const k of ['window', 'document', 'navigator', 'HTMLElement', 'Node', 'Event', 'MouseEvent', 'KeyboardEvent',
  'getComputedStyle', 'requestAnimationFrame', 'cancelAnimationFrame', 'MutationObserver']) {
  if (dom.window[k] !== undefined) {
    const v = typeof dom.window[k] === 'function' && /^[a-z]/.test(k) ? dom.window[k].bind(dom.window) : dom.window[k]
    Object.defineProperty(globalThis, k, { configurable: true, writable: true, value: v })
  }
}
globalThis.IS_REACT_ACT_ENVIRONMENT = true

const errors = []
console.error = (...a) => { errors.push(a.map(String).join(' ').slice(0, 300)) }

const HERE = new URL('./', import.meta.url)
const PLUGIN = new URL('../../plugins/account-pool/desktop/plugin.js', import.meta.url)
const src = fs.readFileSync(PLUGIN, 'utf8')
  .replaceAll("from '@hermes/plugin-sdk'", `from '${new URL('sdk-stub.mjs', HERE).href}'`)
  .replace("from 'react'", `from '${new URL('react-shim.mjs', HERE).href}'`)
const UNDER_TEST = fileURLToPath(new URL('.plugin.under-test.mjs', HERE))
fs.writeFileSync(UNDER_TEST, src)

const React = require('react')
const h = React.createElement
const { QueryClient, QueryClientProvider } = await import(NM + '@tanstack/react-query/build/modern/index.js')
const { render, screen, fireEvent, waitFor, within, cleanup, act } = require('@testing-library/react')
const sdk = await import(new URL('sdk-stub.mjs', HERE).href)
const plugin = (await import(new URL('.plugin.under-test.mjs', HERE).href)).default
fs.unlinkSync(UNDER_TEST)

const fx = JSON.parse(fs.readFileSync(new URL('fixtures.json', HERE), 'utf8'))
// The hour chart of the Report tab: 7 days x 24 hours, busy from 09:00 to 21:00.
function chart(window, busy) {
  const days = []
  for (let back = 6; back >= 0; back--) {
    const d = new Date()
    d.setHours(0, 0, 0, 0)
    d.setDate(d.getDate() - back)
    const used = Array.from({ length: 24 }, (_, hr) => (busy && hr >= 9 && hr < 21 ? ((hr * 7 + back * 13) % 40) + 5 : 0))
    days.push({
      start: d.getTime() / 1000, date: `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`,
      dow: d.toLocaleDateString('en-US', { weekday: 'short' }), used, tokens: used.map(v => v * 90000), requests: used.map(v => v)
    })
  }
  return { window, has_usage: true, days }
}
for (const [path, rep] of Object.entries(fx)) {
  if (path.startsWith('/report?')) rep.chart = chart(rep.window, rep.snapshots > 0)
}
// a schedule window three days away: its day must show once, not twice
fx['/status?provider=anthropic'].schedules[0].next = Math.floor(Date.now() / 1000) + 3 * 86400
// the forecast 2 hours from now, whenever the test runs (a day further, the time gains a weekday)
const fc = fx['/status?provider=anthropic'].forecast
const shift = Math.floor(Date.now() / 1000) + 2 * 3600 - fc.full_at
fc.full_at += shift
fc.back_at += shift
// weekly limits 2.6 days from now, whenever the test runs; a limit of 55% makes heidi's week (57%) read high
{
  const st = fx['/status?provider=anthropic']
  const weekReset = Math.floor(Date.now() / 1000) + Math.round(2.6 * 86400)
  for (const r of [...st.rotation, ...st.parked]) {
    if (!r.week) continue
    r.week.reset = weekReset
    for (const m of r.week.models) m[2] = weekReset
  }
  st.rotation.find(r => r.label === 'heidi@example.com').usage.reset = weekReset
  st.alert_week_above = 55
  // dave benched by balance until his week resets: `back ...` belongs on the week's line
  Object.assign(st.rotation.find(r => r.label === 'dave@example.com'), { state: 'BENCHED', back_at: weekReset })
}
const calls = []
let failNext = null
const store = {}
let stepCount = 0
async function rest(path, opts = {}) {
  const method = opts.method || 'GET'
  calls.push({ method, path, body: opts.body })
  if (failNext) { const e = failNext; failNext = null; throw e }
  if (method === 'GET') {
    if (!(path in fx)) throw new Error(`404: {"detail":"no fixture ${path}"}`)
    return JSON.parse(JSON.stringify(fx[path]))
  }
  const b = opts.body || {}
  if (path === '/live') return { ok: true, ts: Date.now() / 1000, rows: [], message: '' }
  if (path === '/doctor') return { checks: [{ level: 'ok', text: 'balance timer active' }, { level: 'warn', text: 'something to look at' }], empty: false }
  if (path === '/action') {
    if (b.action === 'balance') return { ok: true, rc: 0, output: 'balance: order unchanged.' }
    if (b.action === 'check') return { ok: true, rc: 0, output: 'all logins match' }
    if (b.action === 'notify') return { ok: true, rc: 0, output: b.target === 'test' ? 'Test sent: desktop ok' : 'saved' }
    return { ok: true, rc: 0, output: `${b.action} done for ${b.target}` }
  }
  if (path === '/signin/start') {
    if (b.method === 'browser' && b.target === 'busy@example.com')   // Hermes fell back to a device code
      return { flow: 'F2', kind: 'device', url: 'https://auth.example/device', user_code: 'ABCD-1234', label: b.target, mode: b.mode, verify: true, expires_in: 900, notice: 'Port 1455 on this computer is taken (another Codex sign-in may be waiting, maybe in a terminal), so Hermes signs in with a code instead.' }
    if (b.method === 'browser') {
      const deny = b.target === 'deny@example.com'
      return { flow: deny ? 'F4' : 'F3', kind: 'browser', url: 'https://auth.openai.com/oauth/authorize?x=' + (deny ? 4 : 3), user_code: null, listening: true, label: b.target, mode: b.mode, verify: true, expires_in: 900, notice: null }
    }
    if (b.provider === 'openai-codex' || b.mode === 'relogin')
      return { flow: 'F2', kind: 'device', url: 'https://auth.example/device', user_code: 'ABCD-1234', label: b.target, mode: b.mode, verify: true, expires_in: 900 }
    return { flow: 'F1', kind: 'code', url: 'https://claude.ai/oauth/authorize?x=1', user_code: null, label: b.target, mode: b.mode, verify: true, expires_in: 900 }
  }
  if (path === '/signin/step') {
    if (b.flow === 'F3') {
      if (!b.code) return { status: 'pending' }
      return b.code.includes('state=ok') ? { status: 'done', output: 'Added codex9@example.com.' }
        : { status: 'error', message: 'This address belongs to another sign-in. Open the link from this window.' }
    }
    if (b.flow === 'F4') return { status: 'error', final: true, message: 'OpenAI refused the sign-in: access_denied. Start again.' }
    if (b.flow === 'F1') return b.code === 'bad' ? { status: 'error', message: 'Token exchange failed: bad code' } : { status: 'done', output: 'Added user9@example.com.' }
    stepCount += 1
    return stepCount < 2 ? { status: 'pending' } : { status: 'done', output: 'Signed in again.' }
  }
  if (path === '/signin/cancel') return { ok: true }
  if (path === '/wake') return { ok: true, rc: 0, output: `wake: 1 woken\n  - woke ${b.targets.join(', ')}` }
  if (path === '/wake/settings') return { ok: true, output: `Automatic wake ${b.auto ? 'on' : 'off'} [anthropic]`, wake: { auto: b.auto, model: b.model } }
  if (path === '/privacy') {
    fx['/status?provider=anthropic'].privacy = b.on
    fx['/summary?provider=anthropic'].privacy = b.on
    return { ok: true, rc: 0, output: b.on ? 'Email masking on' : 'Email masking off', privacy: b.on }
  }
  throw new Error('unexpected ' + path)
}

const regs = []
const ctx = {
  rest,
  storage: { get: (k, d) => (k in store ? store[k] : d), set: (k, v) => { store[k] = v }, remove: k => { delete store[k] } },
  os: { openExternal: async () => true },
  onDispose: () => {},
  registerMany: cs => { regs.push(...cs); return () => {} }
}
plugin.register(ctx)
const areas = regs.map(r => r.area).sort()
console.log('registered areas:', areas.join(', '))
if (!document.querySelector('style[data-plugin="account-pool"]')) throw new Error('style not injected')

let qc
function mount(id) {
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const reg = regs.find(r => r.id === id)
  return render(h(QueryClientProvider, { client: qc }, reg.render()))
}
const lastPost = path => [...calls].reverse().find(c => c.method === 'POST' && c.path === path)
// a time more than 20 hours away names its weekday and date: `Wed, Nov 11, 08:59 AM` (en-US), `Wed 11 Nov, 08:59` (en-GB)
const FAR = '[A-Z][a-z]{2},? (?:\\d{1,2} [A-Z][a-z]{2}|[A-Z][a-z]{2} \\d{1,2}),? \\d{2}:\\d{2}'
const ok = (cond, msg) => { if (!cond) throw new Error('FAILED: ' + msg); console.log('ok -', msg) }
const click = el => act(async () => { fireEvent.click(el) })

const status = fx['/status?provider=anthropic']

// ── accounts view ──
mount('page')
await waitFor(() => { if (!document.querySelector('.hap-table')) throw new Error('no table yet') }, { timeout: 4000 })
const rows = document.querySelectorAll('.hap-table')[0].querySelectorAll('tbody tr')
ok(rows.length === status.rotation.length, `rotation table has ${rows.length} rows`)
const parkedRows = document.querySelectorAll('.hap-table')[1]?.querySelectorAll('tbody tr') || []
ok(parkedRows.length === status.parked.length, `parked table has ${parkedRows.length} rows`)
{
  // parked accounts: the timer still reads them, so they show their reset and their day
  const ptable = document.querySelectorAll('.hap-table')[1]
  const heads = [...ptable.querySelectorAll('thead th')].map(t => t.textContent)
  const col = heads.indexOf('Resets')
  ok(col > 0 && heads.includes('5-hour + weekly usage'), `parked table has a Resets column (${heads.filter(Boolean).join(', ')})`)
  const cell = (row, i) => row.querySelectorAll('td')[i].textContent
  const [ivanRow, judyRow] = parkedRows
  const line = (row, which) => row.querySelectorAll('td')[col].querySelector(`[data-reset="${which}"]`)?.textContent
  ok(/\d{2}:\d{2}/.test(line(ivanRow, '5h')), `a parked account mid-window shows when it resets (${line(ivanRow, '5h')})`)
  ok(line(judyRow, '5h') === 'not started', 'a parked account whose window ended reads "not started"')
  ok(new RegExp(`^${FAR}`).test(line(judyRow, 'week') || ''), `under it, when its week resets, with its date (${line(judyRow, 'week')})`)
  const tip = row => row.querySelector('.hap-spark-cell')?.getAttribute('aria-label') || ''
  ok(tip(ivanRow).startsWith('5-hour window, last 5 hours: 5% to 29%, highest 29%.'), `the parked sparkline tells the 5 hours: ${tip(ivanRow).split('\n')[0]}`)
  ok(/Highest 5-hour window in the last 24 hours: 48% at [^\n]*\d{2}:\d{2}[^\n]*\.$/.test(tip(judyRow)) && judyRow.querySelector('svg.hap-spark'),
    'a flat parked sparkline still tells the day\'s highest reading')
  ok(tip(rows[0]).includes('Highest 5-hour window in the last 24 hours: 10%'), 'rotation sparklines carry the same tooltip')
  ok(screen.getByText(/the balance timer still reads its usage/), 'the parked section says its usage is still read')
}
ok(within(rows[0]).getByText(status.rotation[0].label), 'first account label shown')
{
  // two bars per account: the 5-hour window on top, the week below; the resets line up with them
  const weeks = [...document.querySelectorAll('.hap-table')[0].querySelectorAll('[data-week]')]
  ok(weeks.length === status.rotation.filter(r => r.week && r.week.pct != null).length, `every rotation row with a weekly reading has a week bar (${weeks.length})`)
  const byLabel = label => [...rows].find(r => r.textContent.includes(label))
  const bars = label => [...byLabel(label).querySelectorAll('.hap-usage2 > .hap-line')]
    .map(l => [l.dataset.limit, l.querySelector('.hap-ulabel').textContent, l.querySelector('.hap-pct').textContent, l.querySelectorAll('.hap-bar').length])
  ok(JSON.stringify(bars('heidi@example.com')) === JSON.stringify([['5h', '5h', '12%', 1], ['week', 'week', '57%', 1]]),
    `the 5-hour bar sits above the week bar (${JSON.stringify(bars('heidi@example.com'))})`)
  const heidi = byLabel('heidi@example.com').querySelector('[data-week]')
  ok(heidi.dataset.week === 'high' && heidi.querySelector('.hap-pct').classList.contains('hap-warn')
    && heidi.querySelector('.hap-bar').classList.contains('warn'), `a week at or above the alert limit reads high (${heidi.dataset.week})`)
  const wtip = byLabel('heidi@example.com').querySelector('.hap-usage2').getAttribute('aria-label')
  ok(wtip.includes('5-hour window: 12%, resets') && new RegExp(`Weekly limit: 57%, resets ${FAR}`).test(wtip)
    && wtip.includes('Opus week: 64% (caps that model only)') && wtip.includes('Balance orders accounts by the fuller of the two'),
    `the tip names the 5-hour window, the week with its reset day and date, and the model limits`)
  const carol = byLabel('carol@example.com').querySelector('[data-week]')
  ok(carol.querySelector('.hap-pct').textContent === '13%' && carol.dataset.week === 'ok'
    && !carol.querySelector('.hap-pct').classList.contains('hap-warn'), 'a week below the limit reads plain')
  const erin = bars('erin@example.com')
  ok(erin[0][2] === '0%' && erin[1][2] === '0%', `an idle window draws an empty 5-hour bar (${JSON.stringify(erin)})`)
  const grace = byLabel('grace@example.com')
  ok(!grace.querySelector('[data-week]') && !grace.querySelector('.hap-usage2') && grace.querySelectorAll('.hap-bar').length === 1,
    'no weekly reading: the single bar, as before')
  ok([...parkedRows].every(r => r.querySelector('[data-week]')), 'parked rows show their week too')
  const resets = label => [...byLabel(label).querySelectorAll('.hap-resets2 > .hap-line')].map(l => [l.dataset.reset, l.textContent])
  const hr = resets('heidi@example.com')
  ok(hr.length === 2 && hr[0][0] === '5h' && /\d{2}:\d{2}/.test(hr[0][1]) && hr[0][1] !== hr[1][1] && hr[1][0] === 'week' && new RegExp(`^${FAR}`).test(hr[1][1]),
    `Resets: the 5-hour reset on top, the week's (with its day and date) below (${JSON.stringify(hr)})`)
  const er = resets('erin@example.com')
  ok(er[0][1] === 'not started' && /\d{2}:\d{2}/.test(er[1][1]), `an idle window reads "not started" above the week's reset (${JSON.stringify(er)})`)
  const dr = resets('dave@example.com')
  ok(/\d{2}:\d{2}/.test(dr[0][1]) && !dr[0][1].startsWith('back') && new RegExp(`^back ${FAR}`).test(dr[1][1]),
    `benched until the week resets: "back" on the week's line (${JSON.stringify(dr)})`)
  ok(!byLabel('grace@example.com').querySelector('.hap-resets2'), 'no weekly reading: one reset, as before')
}
ok(document.querySelectorAll('.hap-bar').length >= status.rotation.filter(r => r.usage && r.usage.pct != null).length, 'usage bars drawn')
ok(document.querySelectorAll('svg.hap-spark').length > 0, 'sparklines drawn')
ok(screen.getByText('Tokens, last 24 h') && screen.getByText('Tokens, 24 h', { selector: 'span' }), 'tokens card and column shown')
ok(rows[0].textContent.includes('1.2M'), 'tokens of the first account shown compact')
ok(screen.getByText('rotation: fill_first'), 'rotation mode shown in the header')
ok(document.querySelector('[data-card="forecast"]')?.textContent.includes('Every account ≥ 90%')
  && /~\d\d:\d\d/.test(document.querySelector('[data-card="forecast"]').textContent), 'forecast card with the time')
ok(screen.getByText(/New sessions start on #1/), 'rotation table explains where new sessions start')
ok(!screen.queryByText(/Hermes rotation is not fill_first/), 'no rotation banner while every profile uses fill_first')
ok(screen.getByText(/at API prices$/) && screen.getAllByText(/^\d+ requests$/).length, 'tokens card shows the API price and the requests on two lines')
ok(within(rows[1]).getByText(/Mon-Fri 09:00-17:00/), 'schedule chip on the scheduled account')
const schedTable = document.querySelector('[data-table="schedules"]')
ok(schedTable && schedTable.querySelectorAll('tbody tr').length === status.schedules.length, 'schedules table lists every schedule')
ok(within(schedTable).getByText('not in the pool'), 'a schedule for an account no longer in the pool is flagged')
ok(/next (Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d\d:\d\d/.test(schedTable.textContent) &&
  !/(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Mon|Tue|Wed|Thu|Fri|Sat|Sun)/.test(schedTable.textContent),
'a schedule window days away shows its day once')

// live usage
await click(screen.getByText('Live usage').closest('button'))
await waitFor(() => ok(lastPost('/live'), 'Live usage posts /live'))

// park with "In 2 hours"
await click(within(rows[0]).getByLabelText('Park (take out of rotation)'))
ok(screen.getByText(`Park ${status.rotation[0].label}?`), 'park dialog opens')
await click(screen.getByText('In 2 hours'))
await click(screen.getAllByText('Park').find(b => b.tagName === 'BUTTON'))
await waitFor(() => ok(lastPost('/action')?.body.until === '+2h' && lastPost('/action').body.target === status.rotation[0].id, 'park sends id and until=+2h'))

// park "At…" custom time
await click(within(rows[1]).getByLabelText('Park (take out of rotation)'))
await click(screen.getByText('At…'))
const until = document.querySelector('input[placeholder^="17:00"]')
await act(async () => { fireEvent.change(until, { target: { value: '+90m' } }) })
await click(screen.getAllByText('Park').find(b => b.tagName === 'BUTTON'))
await waitFor(() => ok(lastPost('/action')?.body.until === '+90m', 'custom until sent'))

// park schedule: a new one, with Saturday added and a window past midnight
await click(within(rows[0]).getByLabelText('Park on a schedule'))
ok(screen.getByText(`Park ${status.rotation[0].label} on a schedule`), 'schedule dialog opens')
await click(screen.getByText('Sat'))
await act(async () => { fireEvent.change(document.querySelector('input[aria-label="Parked from"]'), { target: { value: '22:00' } }) })
await act(async () => { fireEvent.change(document.querySelector('input[aria-label="Parked until"]'), { target: { value: '06:00' } }) })
await click(screen.getByText('Add schedule'))
await waitFor(() => {
  const b = lastPost('/action')?.body
  ok(b.action === 'schedule' && b.target === status.rotation[0].id && b.every === 'mon,tue,wed,thu,fri,sat 22:00-06:00', 'schedule posts the id, days and hours')
})
// an existing schedule opens for editing; a bad time is flagged and not sent
await click(within(rows[1]).getByLabelText('Park on a schedule'))
ok(screen.getByText('Save schedule'), 'an existing schedule opens for editing')
const before = calls.length
await act(async () => { fireEvent.change(document.querySelector('input[aria-label="Parked from"]'), { target: { value: '25:00' } }) })
ok(screen.getAllByText(/Pick at least one day and two different times/).length, 'an invalid time is flagged')
await click(screen.getByText('Save schedule'))
ok(calls.length === before, 'an invalid schedule is not posted')
await click(screen.getByText('Cancel'))
// remove a schedule
await click(within(document.querySelector('[data-table="schedules"] tbody tr')).getByLabelText('Remove schedule'))
await click(screen.getAllByText('Remove schedule').find(b => b.tagName === 'BUTTON' && !b.getAttribute('aria-label')))
await waitFor(() => ok(lastPost('/action')?.body.action === 'unschedule' && lastPost('/action').body.target === status.schedules[0].label, 'unschedule posts the label'))

// limit reset: no button without the backend's mode (an older backend), a dialog with the provider's page with it
ok(!document.querySelector('[aria-label="Limit reset"]') === !status.reset, 'reset button follows the backend')
await click(within(rows[0]).getByLabelText('Limit reset'))
ok(screen.getByText(/claude\.ai\/settings\/usage/), 'reset dialog names the page where a reset is used')
await click(screen.getByText('Check now'))
await waitFor(() => ok(lastPost('/action')?.body.action === 'reset' && lastPost('/action').body.target === status.rotation[0].id, 'reset posts the id'))
await click(screen.getAllByText('Close').find(b => b.tagName === 'BUTTON'))

// remove
await click(within(rows[2]).getByLabelText('Remove'))
ok(screen.getByText(`Remove ${status.rotation[2].label}?`), 'remove dialog opens')
await click(screen.getAllByText('Remove').find(b => b.tagName === 'BUTTON' && !b.getAttribute('aria-label')))
await waitFor(() => ok(lastPost('/action')?.body.action === 'remove', 'remove posted'))

// unpark
if (status.parked.length) {
  await click(within(document.querySelectorAll('.hap-table')[1].querySelector('tbody tr')).getByLabelText('Unpark (back into rotation)'))
  await click(screen.getAllByText('Unpark').find(b => b.tagName === 'BUTTON'))
  await waitFor(() => ok(lastPost('/action')?.body.action === 'unpark', 'unpark posted'))
}

// balance -> result dialog
await click(screen.getByText('Balance now').closest('button'))
await click(screen.getAllByText('Balance now').filter(b => b.tagName === 'BUTTON').pop())
await screen.findByText('balance: order unchanged.')
ok(true, 'balance result shown')
await click(screen.getByText('Close'))

// add account (code flow) incl. an error and a retry
await click(screen.getByText('Add account').closest('button'))
const email = document.querySelector('input[placeholder="name@example.com"]')
ok(screen.getByText('Start sign-in').closest('button').disabled, 'start disabled without email')
await act(async () => { fireEvent.change(email, { target: { value: 'user9@example.com' } }) })
await click(screen.getByText('Start sign-in'))
await screen.findByText('Copy link')
ok(lastPost('/signin/start').body.target === 'user9@example.com', 'signin start posts the email')
const codeIn = document.querySelector('input[placeholder^="Paste the whole code"]')
await act(async () => { fireEvent.change(codeIn, { target: { value: 'bad' } }) })
await click(screen.getByText('Finish'))
await screen.findByText('Token exchange failed: bad code')
ok(true, 'step error shown, dialog stays on the code step')
await act(async () => { fireEvent.change(document.querySelector('input[placeholder^="Paste the whole code"]'), { target: { value: 'abc#def' } }) })
await click(screen.getByText('Finish'))
await screen.findByText('Added user9@example.com.')
ok(screen.getByText('Done.'), 'add finished')
await click(screen.getByText('Close'))

// relogin (device flow, polls every 4 s)
await click(within(rows[0]).getByLabelText('Sign in again'))
await click(screen.getByText('Start sign-in'))
await screen.findByText('ABCD-1234')
ok(screen.getByText('Waiting for you to confirm…'), 'device code shown, waiting')
await waitFor(() => screen.getByText('Signed in again.'), { timeout: 12000 })
ok(true, 'device flow polled to done')
await click(screen.getByText('Close'))

// cancel a started sign-in
await click(screen.getByText('Add account').closest('button'))
await act(async () => { fireEvent.change(document.querySelector('input[placeholder="name@example.com"]'), { target: { value: 'x@example.com' } }) })
await click(screen.getByText('Start sign-in'))
await screen.findByText('Copy link')
await click(screen.getByText('Cancel'))
ok(lastPost('/signin/cancel')?.body.flow === 'F1', 'cancel posts /signin/cancel')

// report
await click(screen.getByText('Report'))
await screen.findByText('Busiest hours')
const rep24 = fx['/report?provider=anthropic&hours=24']
ok(document.querySelectorAll('[data-table="accounts"] tbody tr').length === rep24.accounts.length, 'report rows match')
ok(document.querySelectorAll('[data-table="bots"] tbody tr').length === rep24.by_profile.filter(r => r.requests).length, 'tokens per profile (bot) listed')
ok(document.querySelectorAll('[data-table="models"] tbody tr').length === rep24.by_model.filter(r => r.requests).length, 'tokens per model listed')
ok(screen.getAllByText('no name (older tracker)').length === 2, 'tokens counted by a tracker older than 1.3.0 are labelled')
ok(screen.getByText('At API list prices') && screen.getByText(/^\$[\d,.]+\+$/), 'API price card with the unpriced marker')
const cells = document.querySelectorAll('.hap-heat > i')
ok(cells.length === 7 * 24, 'hour chart has 7 x 24 cells')
await act(async () => { fireEvent.mouseEnter(cells[6 * 24 + 9]) })
ok(document.querySelector('.hap-heat-read').textContent.includes('09:00-10:00: quota used'), 'hovering a cell shows its numbers')
const srows = document.querySelectorAll('[data-table="sessions"] tbody tr')
ok(srows.length === 2 && srows[0].textContent.includes('Shipping: admin page for limits') && srows[0].textContent.includes('t_5f2e91')
  && srows[0].textContent.includes('$18.90'), 'sessions table: title, task and API price')
ok(screen.getByText('3 more session(s): 0 tokens, $0.00.'), 'sessions table: the rest')
await click(screen.getByText('Tokens', { selector: 'button' }))
ok(document.querySelector('[data-chart="tokens"]'), 'chart switches to tokens')
await click(screen.getByText('7 days'))
await waitFor(() => ok(calls.some(c => c.path === '/report?provider=anthropic&hours=168'), 'report 7 days fetched'))

// activity
await click(screen.getByText('Activity'))
await waitFor(() => ok(document.querySelectorAll('[data-table="activity"] tbody tr').length === 3, 'activity events listed'))
ok(document.querySelector('[data-table="activity"]').textContent.includes('timerbench alice@example.com (91% >= 90%)'), 'activity shows who and what')
await click(screen.getByText('3 days'))
await waitFor(() => ok(calls.some(c => c.path === '/activity?provider=anthropic&hours=72'), 'activity 3 days fetched'))

// health
await click(screen.getByText('Health'))
await click(screen.getByText('Run doctor').closest('button'))
await screen.findByText('something to look at')
ok(true, 'doctor checks listed')
await click(screen.getByText('Check accounts').closest('button'))
await screen.findByText('all logins match')
await click(screen.getByText('Close'))

// alerts
await click(screen.getByText('Alerts'))
await screen.findByText('Desktop notifications')
await click(screen.getAllByRole('switch')[0])
await waitFor(() => ok(lastPost('/action')?.body.target === 'desktop-off', 'desktop switch posts desktop-off'))
ok(document.querySelector('[data-sdk-select]') && !document.querySelector('select.hap-select'), 'telegram picker is the SDK Select, not a native select')
await act(async () => { fireEvent.change(document.querySelector('[data-sdk-select]'), { target: { value: 'worker-2' } }) })
await waitFor(() => ok(lastPost('/action')?.body.target === 'telegram-via=worker-2', 'telegram via posts'))
await click(screen.getByText('Send a test alert').closest('button'))
await screen.findByText('Test sent: desktop ok')
await click(screen.getByText('Close'))
ok(screen.getByText('Daily summary'), 'daily summary setting shown')
await click(screen.getAllByRole('switch')[2])
await waitFor(() => ok(lastPost('/action')?.body.target === 'daily=08:00', 'daily summary switch posts daily=08:00'))
ok(document.querySelector('[data-setting="bots"]'), 'bot alert setting shown')
const botInput = screen.getByLabelText('Dollars per hour for a bot alert')
await act(async () => { fireEvent.change(botInput, { target: { value: '25' } }) })
await act(async () => { fireEvent.blur(botInput) })
await waitFor(() => ok(lastPost('/action')?.body.target === 'bots=25', 'bot alert amount posts bots=25'))
await click(screen.getAllByRole('switch')[3])
await waitFor(() => ok(lastPost('/action')?.body.target === 'bots-off', 'bot alert switch posts bots-off'))
await click(screen.getByText('Send the summary now').closest('button'))
await waitFor(() => ok(lastPost('/action')?.body.target === 'summary', 'send the summary now posts summary'))
await click(screen.getByText('Close'))

// provider switch -> empty state
await click(screen.getByText('Accounts', { selector: 'button' }))
await click(screen.getByText(/^openai-codex/))
await screen.findByText('No openai-codex accounts yet.')
ok(store.provider === 'openai-codex', 'provider choice stored')

// codex add: browser sign-in by default, a pasted address, a refused sign-in, the device code
await click(screen.getAllByText('Add account')[0].closest('button'))
ok(screen.getByText('Browser on this computer').getAttribute('aria-selected') === 'true' && screen.getByText('Device code'),
  'codex offers the browser (default) and the device code')
ok(!screen.queryByText('Authorize, copy the code and paste it here.') && screen.getByText(/localhost:1455 page/),
  'codex steps do not ask for a pasted code')
await act(async () => { fireEvent.change(document.querySelector('input[placeholder="name@example.com"]'), { target: { value: 'codex9@example.com' } }) })
await click(screen.getByText('Start sign-in'))
await screen.findByText('Waiting for the browser…')
ok(lastPost('/signin/start').body.method === 'browser' && lastPost('/signin/start').body.provider === 'openai-codex',
  'browser sign-in started for openai-codex')
ok(document.querySelector('.hap-link')?.textContent.startsWith('https://auth.openai.com/oauth/authorize'), 'sign-in link shown')
await waitFor(() => ok(calls.some(c => c.path === '/signin/step' && c.body.flow === 'F3' && !c.body.code), 'browser sign-in is polled'), { timeout: 5000 })
const addr = () => document.querySelector('input[placeholder^="http://localhost:1455"]')
await act(async () => { fireEvent.change(addr(), { target: { value: 'http://localhost:1455/auth/callback?code=x&state=bad' } }) })
await click(screen.getByText('Finish'))
await screen.findByText(/belongs to another sign-in/)
ok(screen.getByText('Waiting for the browser…'), 'a wrong address keeps the sign-in waiting')
await act(async () => { fireEvent.change(addr(), { target: { value: 'http://localhost:1455/auth/callback?code=x&state=ok' } }) })
await click(screen.getByText('Finish'))
await screen.findByText('Added codex9@example.com.')
ok(screen.getByText('Done.'), 'pasted address finishes the browser sign-in')
await click(screen.getByText('Close'))

await click(screen.getAllByText('Add account')[0].closest('button'))
await act(async () => { fireEvent.change(document.querySelector('input[placeholder="name@example.com"]'), { target: { value: 'deny@example.com' } }) })
await click(screen.getByText('Start sign-in'))
await screen.findByText(/OpenAI refused the sign-in/, {}, { timeout: 5000 })
ok(screen.getByText('Start sign-in') && document.querySelector('input[placeholder="name@example.com"]').value === 'deny@example.com',
  'a refused sign-in goes back to the start, email kept')
await click(screen.getByText('Device code'))
ok(screen.getByText(/often turn this off/) && screen.getByText('Enter the code shown here and authorize.'), 'device code choice explained')
await click(screen.getByText('Start sign-in'))
await screen.findByText('ABCD-1234')
ok(lastPost('/signin/start').body.method === 'device' && screen.getByText(/sign in with the browser instead/),
  'device code sign-in with the workspace hint')
await click(screen.getByText('Cancel'))
ok(lastPost('/signin/cancel')?.body.flow === 'F2', 'cancel ends the device sign-in')
await click(screen.getAllByText('Add account')[0].closest('button'))
await act(async () => { fireEvent.change(document.querySelector('input[placeholder="name@example.com"]'), { target: { value: 'busy@example.com' } }) })
await click(screen.getByText('Start sign-in'))
await screen.findByText('ABCD-1234')
ok(lastPost('/signin/start').body.method === 'browser' && /Port 1455 on this computer is taken/.test(document.querySelector('[data-notice="signin"]')?.textContent || ''),
  'busy callback port: Hermes signs in with a device code and the page says why')
await click(screen.getByText('Cancel'))
cleanup()

// a profile that does not use fill_first -> banner with the fix
store.provider = 'anthropic'
const savedMode = fx['/status?provider=anthropic'].rotation_mode
const rr = savedMode.profiles.map(r => r.profile === 'worker-3' ? { ...r, strategy: 'round_robin', configured: 'round_robin' } : r)
fx['/status?provider=anthropic'].rotation_mode = { ...savedMode, profiles: rr, other: rr.filter(r => r.strategy !== 'fill_first') }
mount('page')
await screen.findByText(/Hermes rotation is not fill_first in worker-3 \(round_robin\)/)
ok(screen.getByText('rotation: fill_first, 1 profile(s) differ'), 'rotation banner and header warning for a round_robin profile')
await click(screen.getByText('Use fill_first', { selector: 'button' }))
ok(screen.getByText('Use fill_first in worker-3?'), 'banner button asks before it changes the strategy')
await click(screen.getAllByText('Use fill_first').filter(b => b.tagName === 'BUTTON').pop())
await waitFor(() => {
  const b = lastPost('/action')?.body
  ok(b.action === 'strategy' && b.target === 'fill_first' && JSON.stringify(b.only) === '["worker-3"]', 'banner fix posts fill_first for that profile only')
})
// the strategy dialog: one Select per profile; changes are grouped per value
await click(screen.getByLabelText('Change the rotation strategy'))
ok(screen.getByText('Rotation strategy') && screen.getByText('New sessions take'), 'header opens the strategy dialog')
const sels = [...document.querySelectorAll('[role="dialog"] select')]
ok(sels.length === rr.length && sels[rr.findIndex(r => r.profile === 'worker-3')].value === 'round_robin', 'one strategy picker per profile, showing the current value')
ok(screen.getByText(/ignore the order balance sets/), 'warning while a profile is not on fill_first')
await click(screen.getByText('fill_first', { selector: 'button' }))
ok(!screen.queryByText(/ignore the order balance sets/) && screen.getByText('Save (1 profile)'), '"every profile" button sets them all; only real changes count')
await act(async () => { fireEvent.change(sels[0], { target: { value: 'random' } }) })
await click(screen.getByText('Save (2 profiles)'))
await waitFor(() => {
  const posts = calls.filter(c => c.method === 'POST' && c.path === '/action').slice(-2).map(c => c.body)
  ok(posts.some(b => b.target === 'random' && JSON.stringify(b.only) === JSON.stringify([rr[0].profile]))
    && posts.some(b => b.target === 'fill_first' && JSON.stringify(b.only) === '["worker-3"]'), 'strategy dialog posts one change per value')
})
fx['/status?provider=anthropic'].rotation_mode = savedMode
cleanup()

// processes that still run an older session tracker -> one info banner with the fixes
const savedTracker = fx['/status?provider=anthropic'].tracker
mount('page')
await screen.findByText('Next session starts on')
ok(!document.querySelector('[data-banner="tracker"]'), 'no tracker banner while every process is current')
cleanup()
fx['/status?provider=anthropic'].tracker = { version: '1.4.0', unnamed_since: null, stale: [
  { kind: 'gateway', pid: null, profiles: ['worker-2'], platforms: ['telegram'], tracker: 'older than 1.4.0', last_seen: 0, fix: 'hermes gateway restart (it serves the Telegram bots and cron jobs)' },
  { kind: 'desktop', pid: 7, profiles: ['default'], platforms: ['desktop'], tracker: '1.3.9', last_seen: 0, fix: 'restart Hermes Desktop' }] }
mount('page')
await waitFor(() => ok(document.querySelector('[data-banner="tracker"]'), 'tracker banner shown'))
const tb = document.querySelector('[data-banner="tracker"]').textContent
ok(/the gateway \(worker-2\), Hermes Desktop \(default\) still run an older session tracker than 1\.4\.0/.test(tb)
  && tb.includes('Fix: hermes gateway restart') && tb.includes('restart Hermes Desktop'), 'tracker banner names the processes and the fixes')
cleanup()
fx['/status?provider=anthropic'].tracker = { version: '1.4.0', stale: [], unnamed_since: Math.floor(Date.now() / 1000) - 600 }
mount('page')
await waitFor(() => ok(/without a bot name until/.test(document.querySelector('[data-banner="tracker"]')?.textContent || ''), 'tracker banner for tokens without a bot name'))
fx['/status?provider=anthropic'].tracker = savedTracker
cleanup()

// a bot that uses far more than usual -> banner with a shortcut to the sessions
const savedAlerts = fx['/status?provider=anthropic'].alerts
fx['/status?provider=anthropic'].alerts = [{ key: 'anthropic:bot:worker-1', since: Math.floor(Date.now() / 1000) - 300, kind: 'bot', profile: 'worker-1',
  text: 'worker-1 is using far more than usual: $20.00 and 100 requests in the last hour (20x its usual hour). Busiest session: Shipping: admin page for limits.' }]
mount('page')
await waitFor(() => ok(document.querySelector('[data-alert="bot"]')?.textContent.includes('worker-1 is using far more than usual'), 'bot alert banner'))
await click(screen.getByText('See sessions', { selector: 'button' }))
await screen.findByText('Busiest hours')
ok(document.querySelector('[data-table="sessions"]'), 'See sessions opens the report')
fx['/status?provider=anthropic'].alerts = savedAlerts
store.view = 'accounts'
cleanup()

// multi-line tooltips keep their line breaks
ok(document.querySelector('style[data-plugin="account-pool"]').textContent.includes('.hap-ml{white-space:pre-line'), 'multi-line tip style present')

// backend missing -> setup hint
store.provider = 'anthropic'
failNext = new Error('404: {"detail":"Not Found"}')
mount('page')
await screen.findByText(/The account-pool backend did not answer/)
ok(screen.getByText(/plugins.enabled/), 'setup hint for a missing backend')
ok(document.querySelector('.hap-setup-steps ol.hap-steps') && screen.getByText('hermes account anthropic setup'),
  'missing backend: numbered steps with the setup command')
ok(screen.getByText(/Skip "Install here"/), 'missing backend: warns off Hermes\' Install here button')
cleanup()
// any other error keeps the plain message, without the setup steps
failNext = new Error('500: {"detail":"boom"}')
mount('page')
await screen.findByText(/The account-pool backend did not answer/)
ok(!document.querySelector('.hap-setup-steps'), 'other backend errors: no setup steps')
cleanup()

// wake: the idle accounts are preselected and their ids posted; the settings are saved apart
const idleIds = status.rotation.filter(r => r.window && r.window.idle).map(r => r.id)
mount('page')
await screen.findByText('Next session starts on')
const graceRow = [...document.querySelectorAll('.hap-table')[0].querySelectorAll('tbody tr')].find(r => r.textContent.includes('grace@example.com'))
ok(within(graceRow).getByText('not started'), 'an idle 5-hour window reads "not started" under Resets')
await click(screen.getByText('Wake').closest('button'))
ok(screen.getByText('Wake accounts') && screen.getByText(/one tiny request to claude-haiku-4-5\)/), 'wake dialog opens and names the model')
const boxes = [...document.querySelectorAll('[data-wake-row] input[type="checkbox"]')]
ok(idleIds.length === 2 && boxes.length === status.rotation.length && boxes.filter(b => b.checked).length === idleIds.length
  && idleIds.every(id => document.querySelector(`[data-wake-row="${id}"] input`).checked), 'only the idle accounts are preselected')
ok(boxes.filter(b => b.disabled).length === status.rotation.length - idleIds.length, 'an account with a running window cannot be picked')
ok(document.querySelector(`[data-wake-row="${status.rotation[1].id}"]`).textContent.includes('failed'), 'a failed wake is shown')
const all = screen.getByLabelText('Select every account that can be woken')
ok(all.checked && !all.indeterminate && !all.disabled, 'select all is ticked when every account that can be woken is picked')
await click(document.querySelector(`[data-wake-row="${idleIds[0]}"] input`))
ok(screen.getByText('Wake 1 account'), 'unticking an account updates the button')
ok(!all.checked && all.indeterminate, 'select all shows a mixed state when some are picked')
await click(all)
ok(screen.getByText('Wake 2 accounts') && boxes.filter(b => b.checked).length === 2 && all.checked, 'select all picks every account that can be woken')
await click(all)
ok(screen.getByText('Wake 0 accounts').closest('button').disabled && !boxes.some(b => b.checked), 'select all again clears the picks')
await click(all)
await screen.findByText(/^Default: claude-haiku-4-5$/)
const modelPick = () => document.querySelector('[data-wake-model] [data-sdk-select]')
ok(modelPick() && modelPick().value === '__default__' && !screen.queryByLabelText('Wake model', { selector: 'input' })
  && [...modelPick().options].map(o => o.value).join() === '__default__,claude-opus-4-5-20251101,claude-sonnet-4-5-20250929,claude-haiku-4-5-20251001',
  'the wake model is picked from the account\'s model list, the default first')
ok(document.querySelector('[data-wake-source="saved"]').textContent.startsWith('The account\'s own list, read at'), 'the picker says where the list comes from')
ok(calls.filter(c => c.path === '/wake/models?provider=anthropic').length === 1, 'the model list is asked for once')
await click(screen.getByText('Wake 2 accounts'))
await screen.findByText(/^wake: 1 woken/)
ok(JSON.stringify([...lastPost('/wake').body.targets].sort()) === JSON.stringify([...idleIds].sort()), 'wake posts the picked ids')
ok(!calls.some(c => c.path === '/wake/settings'), 'an unchanged model is not saved before the wake')
await click(screen.getByText('Close'))
await click(screen.getByText('Wake').closest('button'))
ok(!screen.queryByText('Save settings'), 'nothing to save until a setting changes')
await waitFor(() => ok(modelPick(), 'the model list is there again'))
await act(async () => { fireEvent.change(modelPick(), { target: { value: 'claude-sonnet-4-5-20250929' } }) })
ok(screen.getByText('Save settings'), 'a picked model can be saved')
await click(screen.getByText('Wake 2 accounts'))
await screen.findByText(/^wake: 1 woken/)
const iSet = calls.findIndex(c => c.path === '/wake/settings')
ok(iSet >= 0 && calls[iSet].body.model === 'claude-sonnet-4-5-20250929' && !('auto' in calls[iSet].body)
  && calls.findLastIndex(c => c.path === '/wake') > iSet, 'wake saves the picked model first, so the wake goes to it')
await click(screen.getByText('Close'))
await click(screen.getByText('Wake').closest('button'))
await waitFor(() => ok(modelPick(), 'the model list is there again'))
await click(within(document.querySelector('[role="dialog"]')).getByRole('switch'))
await act(async () => { fireEvent.change(modelPick(), { target: { value: 'claude-haiku-4-5-20251001' } }) })
ok(!screen.queryByText(/The balance timer is off/), 'no timer warning while the timer runs')
await click(screen.getByText('Save settings'))
await waitFor(() => ok(lastPost('/wake/settings')?.body.auto === true && lastPost('/wake/settings').body.model === 'claude-haiku-4-5-20251001',
  'settings post auto and the model'))
await click(screen.getByText('Close'))
cleanup()

// wake: the model back to the default; a model set by hand that the list lacks; no list: type the id
const wm = fx['/wake/models?provider=anthropic']
status.wake.model = 'claude-old-1'
mount('page')
await screen.findByText('Next session starts on')
await click(screen.getByText('Wake').closest('button'))
await screen.findByText(/^Default: claude-haiku-4-5$/)
ok(modelPick().value === 'claude-old-1' && screen.getByText('claude-old-1 (not in the list)'), 'a model set by hand stays, marked as not in the list')
await act(async () => { fireEvent.change(modelPick(), { target: { value: '__default__' } }) })
await click(screen.getByText('Save settings'))
await waitFor(() => ok(lastPost('/wake/settings')?.body.model === '', 'Default saves an empty model (the adapter\'s choice)'))
await click(screen.getByText('Close'))
cleanup()
status.wake.model = ''
delete fx['/wake/models?provider=anthropic']
mount('page')
await screen.findByText('Next session starts on')
await click(screen.getByText('Wake').closest('button'))
await screen.findByText(/The model list could not be read/)
ok(screen.getByLabelText('Wake model').tagName === 'INPUT' && !modelPick(), 'without a model list the id can be typed')
await click(screen.getByText('Close'))
cleanup()
fx['/wake/models?provider=anthropic'] = wm

// wake: every window running, nothing to pick
const savedWindows = status.rotation.map(r => r.window)
status.rotation.forEach((r, i) => { if (r.window && r.window.idle) r.window = { idle: false, reset: savedWindows[0].reset + 600 * (i + 1) } })
mount('page')
await screen.findByText('Next session starts on')
await click(screen.getByText('Wake').closest('button'))
const none = document.querySelector('[data-wake-none]')
ok(none && /^Every window is running, so there is nothing to wake now\. The first one resets at /.test(none.textContent)
  && screen.getByLabelText('Select every account that can be woken').disabled, 'every window running: said so, select all off')
await click(screen.getByText('Close'))
cleanup()
status.rotation.forEach((r, i) => { r.window = savedWindows[i] })

// email masking: the eye button; every email on the page masked, actions still send real targets
store.view = 'accounts'
mount('page')
await screen.findByText('Next session starts on')
ok(document.body.textContent.includes('alice@example.com'), 'emails shown while masking is off')
await click(screen.getByLabelText(/^Mask emails/))
await waitFor(() => ok(lastPost('/privacy')?.body.on === true, 'the eye button posts privacy on'))
await waitFor(() => ok(!document.body.textContent.includes('@example.com') && document.body.textContent.includes('al•••e@e•••.com'),
  'every email on the page is masked'))
ok(!/\b(heidi|ivan|alice)\b/.test(document.body.textContent) && document.body.textContent.includes('highest: he•••i'),
  'names before @ in the cards are masked too')
ok(![...document.querySelectorAll('[title],[aria-label]')].some(el => /@example\.com/.test(el.getAttribute('title') || '') || /@example\.com/.test(el.getAttribute('aria-label') || '')),
  'tooltips and labels are masked too')
ok(store.privacy === true && screen.getByLabelText(/^Emails are masked/), 'masking remembered; the button says how to undo it')
const mrows = document.querySelectorAll('.hap-table')[0].querySelectorAll('tbody tr')
await click(within(mrows[0]).getByLabelText('Park (take out of rotation)'))
ok(screen.getByText('Park al•••e@e•••.com?'), 'dialog titles are masked')
await click(screen.getAllByText('Park').find(b => b.tagName === 'BUTTON'))
await waitFor(() => ok(lastPost('/action')?.body.target === status.rotation[0].id, 'the action still sends the real account id'))
await click(within(document.querySelector('[data-table="schedules"] tbody tr')).getByLabelText('Remove schedule'))
await click(screen.getAllByText('Remove schedule').find(b => b.tagName === 'BUTTON' && !b.getAttribute('aria-label')))
await waitFor(() => ok(lastPost('/action')?.body.target === status.schedules[0].label, 'unschedule still posts the real label'))
const toast = sdk.host.notes[sdk.host.notes.length - 1].message
ok(!toast.includes('@example.com') && toast.includes('•••'), 'toasts are masked')
cleanup()
mount('chip')
await screen.findByText(new RegExp(`^${fx['/summary?provider=anthropic'].usable}/`))
ok(!document.body.innerHTML.includes('@example.com'), 'status-bar chip tooltip masked')
cleanup()
mount('page')
await screen.findByText('Next session starts on')
await click(screen.getByLabelText(/^Emails are masked/))
await waitFor(() => ok(lastPost('/privacy')?.body.on === false && document.body.textContent.includes('alice@example.com'),
  'the eye button turns masking off again'))
cleanup()

// a timer that systemd has no next run for says so in the header, instead of a bare dash
const tmr = status.timer
status.timer = { ...tmr, next: '', next_ts: null, stuck: true }
mount('page')
await screen.findByText('Next session starts on')
ok(document.body.textContent.includes('next run none, the timer is stuck (see Health)'), 'a stuck timer is named in the header')
cleanup()
status.timer = tmr
mount('page')
await screen.findByText('Next session starts on')
ok(document.body.textContent.includes(`next run ${tmr.next}`) && !document.body.textContent.includes('timer is stuck'),
  'a working timer shows its next run')
cleanup()

// Telegram: the bot's home channel, and a warning when the bot has none
store.provider = 'anthropic'
const savedNotify = fx['/notify?provider=anthropic']
fx['/notify?provider=anthropic'] = { ...savedNotify, telegram_home: false, telegram_chat: null }
mount('page')
await click(await screen.findByText('Alerts'))
await screen.findByText('Desktop notifications')
ok(screen.getByText(/To the bot's home channel \(send \/sethome/) && /no home channel yet/.test(document.querySelector('[data-telegram-home]')?.textContent || ''),
  'telegram: the home channel is named, and a missing one is warned about')
cleanup()
fx['/notify?provider=anthropic'] = { ...savedNotify, telegram_home: null, telegram_chat: '123456' }
mount('page')
await click(await screen.findByText('Alerts'))
await screen.findByText('Desktop notifications')
ok(screen.getByText(/To chat 123456/) && !document.querySelector('[data-telegram-home]'), 'telegram: a chat set with telegram-to= is named')
cleanup()
fx['/notify?provider=anthropic'] = savedNotify

// a parked account removed from the pool outside account-pool
const savedParked = fx['/status?provider=anthropic'].parked
fx['/status?provider=anthropic'].parked = savedParked.map((r, i) => i === 0 ? { ...r, gone: true, usage: null } : r)
mount('page')
await click(await screen.findByText('Accounts', { selector: 'button' }))
await screen.findByText('Next session starts on')
const rowOf = label => [...document.querySelectorAll('tbody tr')].find(tr => tr.textContent.includes(label) && tr.textContent.includes('when unparked'))
ok(/not in the pool/.test(rowOf(savedParked[0].label)?.textContent || '') && !/not in the pool/.test(rowOf(savedParked[1].label)?.textContent || ''),
  'a parked account that left the pool is flagged, the others are not')
cleanup()
fx['/status?provider=anthropic'].parked = savedParked

// status bar chip
mount('chip')
const sum = fx['/summary?provider=anthropic']
await screen.findByText(new RegExp(`^${sum.usable}/${sum.rotation}`))
await click(document.querySelector('button'))
ok(sdk.host.navigated.includes('/accounts'), 'chip opens the page')
cleanup()

// palette entry
regs.find(r => r.area === 'palette').data.run()
ok(sdk.host.navigated.length >= 2, 'palette entry navigates')

const real = errors.filter(e => !/not wrapped in act|ReactDOMTestUtils/.test(e))
console.log(`console.error: ${real.length}`)
real.slice(0, 10).forEach(e => console.log('  ', e))
console.log('toasts:', sdk.host.notes.map(n => `${n.kind}: ${n.message}`).join(' | '))
console.log(real.length ? 'UI TEST: CHECK ERRORS' : 'UI TEST PASSED')
process.exit(real.length ? 1 : 0)
