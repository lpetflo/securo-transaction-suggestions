/*
 * @securo/plugin-sdk — bridge client for Securo plugin pages (ADR 0097, issue #2113).
 *
 * A plugin page runs in a sandboxed iframe with an opaque origin, no token,
 * no storage and no network. This script talks to the host page with
 * postMessage and exposes what the installed manifest allows:
 *
 *   var bridge = SecuroPlugin.connect({ sdkMajor: 1 })
 *   bridge.onContext(function (ctx) { ... theme tokens, lang, dir, privacyMode, role, canWrite ... })
 *   await bridge.ready
 *   await bridge.store.get('settings', 'config')
 *   await bridge.store.list('suggestions', { prefix: '', limit: 100 })
 *   await bridge.store.put('settings', 'config', { ... }, { expectedVersion: 2 })
 *   await bridge.store.delete('suggestions', 'id')
 *   await bridge.action.call('analyze', {})
 *   await bridge.api.get('/api/categories')       // only reads the manifest's api_scopes cover
 *   await bridge.api.get('/api/plugin-ai/agents')
 *   bridge.toast('Saved', 'success')              // info | success | error
 *   bridge.navigate('/transactions')              // in-app paths only
 *   bridge.autoResize()                           // keeps the iframe as tall as the page
 *
 * The host speaks bridge major 1; connect() refuses to proceed against a
 * host that speaks another major. Bundle this file into your page entry;
 * Securo never loads scripts from anywhere else.
 */
(function (global) {
  'use strict'

  var SDK_MAJOR = 1
  var pending = new Map()
  var listeners = []
  var context = null
  var sequence = 0
  var unsupported = false
  var resolveReady
  var rejectReady
  var ready = new Promise(function (resolve, reject) {
    resolveReady = resolve
    rejectReady = reject
  })

  function post(message) {
    if (global.parent === global) return
    global.parent.postMessage(message, '*')
  }

  function emit() {
    for (var i = 0; i < listeners.length; i++) {
      try {
        listeners[i](context)
      } catch (error) {
        console.error('[securo-plugin-sdk] context listener failed', error)
      }
    }
  }

  function handleMessage(event) {
    if (event.source !== global.parent) return
    var data = event.data
    if (!data || typeof data !== 'object' || data.source !== 'securo-host') return
    if (data.type === 'init') {
      context = data.payload || {}
      resolveReady(context)
      emit()
      return
    }
    if (data.type === 'context') {
      context = data.payload || {}
      emit()
      return
    }
    if (data.type === 'unsupported') {
      unsupported = true
      var supported = (data.payload && data.payload.supported) || '?'
      rejectReady(new Error('This page was built for a different Securo bridge (host supports ' + supported + ')'))
      return
    }
    if (data.type === 'response' && data.id) {
      var entry = pending.get(data.id)
      if (!entry) return
      pending.delete(data.id)
      if (data.ok) {
        entry.resolve(data.result)
      } else {
        var message = (data.error && data.error.message) || 'Request failed'
        var error = new Error(message)
        error.bridgeError = true
        entry.reject(error)
      }
    }
  }

  function request(method, params) {
    return new Promise(function (resolve, reject) {
      if (unsupported) {
        reject(new Error('Unsupported bridge version'))
        return
      }
      var id = 'r' + ++sequence
      pending.set(id, { resolve: resolve, reject: reject })
      post({ source: 'securo-plugin', type: 'request', id: id, method: method, params: params || {} })
    })
  }

  function connect(options) {
    options = options || {}
    global.addEventListener('message', handleMessage)
    post({ source: 'securo-plugin', type: 'hello', sdkMajor: options.sdkMajor || SDK_MAJOR })

    return {
      ready: ready,
      sdkMajor: SDK_MAJOR,
      onContext: function (listener) {
        listeners.push(listener)
        if (context) {
          try {
            listener(context)
          } catch (error) {
            console.error('[securo-plugin-sdk] context listener failed', error)
          }
        }
        return function () {
          var index = listeners.indexOf(listener)
          if (index !== -1) listeners.splice(index, 1)
        }
      },
      getContext: function () {
        return context
      },
      store: {
        get: function (collection, key) {
          return request('store.get', { collection: collection, key: key })
        },
        list: function (collection, opts) {
          opts = opts || {}
          return request('store.list', { collection: collection, prefix: opts.prefix, limit: opts.limit })
        },
        put: function (collection, key, data, opts) {
          opts = opts || {}
          return request('store.put', {
            collection: collection,
            key: key,
            data: data,
            expected_version: opts.expectedVersion,
          })
        },
        delete: function (collection, key, opts) {
          opts = opts || {}
          return request('store.delete', {
            collection: collection,
            key: key,
            expected_version: opts.expectedVersion,
          })
        },
      },
      action: {
        call: function (name, args) {
          return request('action.call', { name: name, args: args || {} })
        },
      },
      api: {
        get: function (path) {
          return request('api.get', { path: path })
        },
      },
      toast: function (message, kind) {
        post({ source: 'securo-plugin', type: 'toast', message: String(message), kind: kind || 'info' })
      },
      navigate: function (to) {
        return request('navigate', { to: to })
      },
      resize: function (height) {
        post({ source: 'securo-plugin', type: 'resize', height: height })
      },
      autoResize: function () {
        if (typeof ResizeObserver === 'undefined') return function () {}
        var last = 0
        var send = function () {
          var height = Math.ceil(document.documentElement.getBoundingClientRect().height)
          if (!height) return
          if (Math.abs(height - last) > 4) {
            last = height
            post({ source: 'securo-plugin', type: 'resize', height: height + 8 })
          }
        }
        var observer = new ResizeObserver(send)
        observer.observe(document.documentElement)
        if (document.body) observer.observe(document.body)
        send()
        return function () {
          observer.disconnect()
        }
      },
    }
  }

  global.SecuroPlugin = { connect: connect, SDK_MAJOR: SDK_MAJOR }
})(window)
