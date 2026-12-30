// The built page against a fake host and a minimal DOM (Node's own test runner):
//   node --test tests/test_page.mjs
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import vm from 'node:vm'

const root = join(dirname(fileURLToPath(import.meta.url)), '..')
const read = (path) => readFileSync(join(root, path), 'utf8')
const bundle = read('ui/dist/index.js')

class Node {
  constructor(tag) {
    this.tag = tag
    this.children = []
    this.attributes = {}
    this.listeners = {}
    this.style = { setProperty() {} }
    this.classList = { toggle() {} }
  }
  setAttribute(name, value) { this.attributes[name] = value }
  appendChild(child) { this.children.push(child); return child }
  addEventListener(type, listener) { this.listeners[type] = listener }
  getBoundingClientRect() { return { height: 0 } }
  get textContent() { return this.children.map((c) => (typeof c === 'string' ? c : c.textContent)).join(' ') }
  set textContent(value) { this.children = value === '' ? [] : [String(value)] }
  all(match) {
    return this.children.flatMap((c) => (typeof c === 'string' ? [] : [...(match(c) ? [c] : []), ...c.all(match)]))
  }
}

/** Runs the page; `records` is `{collection: {key: data}}`, `on` overrides host methods. */
async function openPage({ records = {}, on = {} } = {}) {
  const app = new Node('div')
  const calls = []
  const toasts = []
  const listeners = []
  const reply = (data) => listeners.forEach((l) => l({ source: parent, data: { source: 'securo-host', ...data } }))
  const host = {
    'store.get': ({ collection, key }) => {
      const data = records[collection]?.[key]
      return data === undefined ? null : { key, data, version: 1 }
    },
    // As Securo's store: the lowest keys first, at most 500, no way to page.
    'store.list': ({ collection, prefix = '', limit = 100 }) =>
      Object.keys(records[collection] ?? {}).filter((k) => k.startsWith(prefix)).sort()
        .slice(0, Math.min(limit, 500)).map((key) => ({ key, data: records[collection][key], version: 1 })),
    'api.get': ({ path }) => (path.endsWith('/agents') ? { managed: false, agents: [] } : []),
    'action.call': () => ({ ok: true, next_runs: [] }),
    ...on,
  }
  const parent = {
    postMessage(message) {
      if (message.type === 'hello') {
        setImmediate(() => reply({ type: 'init', payload: { lang: 'en', canWrite: true, page: {} } }))
      } else if (message.type === 'toast') toasts.push(message)
      else if (message.type === 'request') {
        calls.push(message)
        Promise.resolve().then(() => host[message.method](message.params)).then(
          (result) => reply({ type: 'response', id: message.id, ok: true, result }),
          (error) => reply({ type: 'response', id: message.id, ok: false, error: { message: error.message } }),
        )
      }
    },
  }
  const window = {
    parent, console, setTimeout, clearTimeout, setInterval() {}, Intl,
    addEventListener: (_, listener) => listeners.push(listener),
    document: {
      documentElement: new Node('html'), body: null, visibilityState: 'visible',
      createElement: (tag) => new Node(tag), createTextNode: String,
      getElementById: (id) => (id === 'root' ? app : null),
    },
  }
  window.window = window
  vm.runInNewContext(bundle, window)
  const settle = async () => { for (let i = 0; i < 400; i++) await new Promise((r) => setImmediate(r)) }
  await settle()
  const button = (label) => app.all((n) => n.tag === 'button' && n.textContent.trim() === label)[0]
  return {
    app, calls, toasts, settle, button,
    cards: () => app.all((n) => n.attributes['data-suggestion-id']),
    click: async (label) => { button(label).listeners.click(); await settle() },
  }
}

const suggestion = (id, over = {}) => ({
  id, transaction_id: 't-' + id, field: 'notes', status: 'pending', created_at: '2026-12-01T00:00:00Z',
  transaction: { description: 'Shop ' + id }, current: { value: '' }, proposed: { value: 'New' }, confidence: 90, ...over,
})

test('the bundle is built from the current sources', () => {
  assert.equal(bundle, `${read('ui/vendor/securo-plugin-sdk.js').trimEnd()}\n;\n${read('ui/src/app.js').trimEnd()}\n`)
})

test('the last run shown is the newest one, not the 20th', async () => {
  const runs = {}
  for (let i = 0; i < 200; i++) {
    const at = new Date(Date.UTC(2026, 5, 1 + i, 2)).toISOString()
    runs['run_' + at.slice(0, 10)] = { id: 'r' + i, started_at: at, finished_at: at, status: 'done', suggested: i, scanned: i }
  }
  const page = await openPage({ records: { runs } })
  assert.match(page.app.textContent, /199 suggestions from 199 transactions/)
})

test('more than 500 suggestions are all there', async () => {
  const suggestions = {}
  for (let i = 0; i < 1100; i++) {
    const id = `sug_202612${String(1 + (i % 20)).padStart(2, '0')}T0${i % 10}0000_${String(i).padStart(8, '0')}`
    suggestions[id] = suggestion(id)
  }
  const page = await openPage({ records: { suggestions } })
  assert.equal(new Set(page.cards().map((c) => c.attributes['data-suggestion-id'])).size, 1100)
})

test('records that cannot be read are an error, not an empty page', async () => {
  for (const [method, collection] of [
    ['store.list', 'suggestions'], ['store.list', 'runs'], ['store.get', 'settings'],
  ]) {
    let broken = true
    const page = await openPage({
      on: {
        [method]: (params) => {
          if (broken && params.collection === collection) throw new Error('Service Unavailable')
          return method === 'store.get' ? null : []
        },
      },
    })
    assert.match(page.app.textContent, /could not load its data: Service Unavailable/)
    assert.doesNotMatch(page.app.textContent, /Nothing waiting for you/)
    broken = false
    await page.click('Retry')
    assert.match(page.app.textContent, /Nothing waiting for you/)
  }
})

test('a first visit without saved records is no error', async () => {
  const page = await openPage()
  assert.match(page.app.textContent, /Nothing waiting for you/)
})

test('a suggestion whose transaction changed stays open and shows the new value', async () => {
  const seen = suggestion('a', { current: { value: 'Old note' } })
  const page = await openPage({
    records: { suggestions: { a: seen } },
    on: {
      'action.call': ({ name }) => (name === 'apply'
        ? { ok: false, changed: true, suggestion: { ...seen, current: { value: 'Typed by hand' } } }
        : { ok: true, next_runs: [] }),
    },
  })
  await page.click('Accept')
  assert.equal(page.cards().length, 1)
  assert.match(page.app.textContent, /Typed by hand/)
  assert.match(page.toasts.at(-1).message, /nothing was applied/)
  assert.ok(page.button('Accept'))
})
