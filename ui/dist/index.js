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
;
/* Transaction suggestions page (vanilla JS, bundled with the bridge SDK).
 * Runs inside a sandboxed iframe: every call to Securo goes through `bridge`. */
(function () {
  'use strict'

  var FIELDS = ['category', 'payee', 'description', 'notes']
  var bridge = SecuroPlugin.connect({ sdkMajor: 1 })

  var STRINGS = {
    en: {
      title: 'Transaction suggestions',
      subtitle: "Your workspace's AI agent reviews transactions and proposes better categories, payees, descriptions or notes. You decide what sticks, and your feedback shapes the next review.",
      analyze: 'Analyze transactions',
      analyzing: 'Analyzing…',
      lastRun: 'Last run {when}: {suggested} suggestions from {scanned} transactions',
      lastRunFailed: 'Last run failed: {error}',
      neverRun: 'No analysis has run yet.',
      readOnly: 'You have read-only access to this workspace. You can review suggestions and their history, but accepting, declining and analyzing need edit access.',
      tabPending: 'Pending',
      tabHistory: 'History',
      tabSettings: 'Settings',
      pendingEmptyTitle: 'Nothing waiting for you',
      pendingEmptyBody: 'Run an analysis to let the AI agent look through recent transactions. Its suggestions will appear here for you to accept, correct or decline.',
      historyEmptyTitle: 'No decisions yet',
      historyEmptyBody: 'Accepted and declined suggestions show up here with your feedback.',
      fieldCategory: 'Category',
      fieldPayee: 'Payee',
      fieldDescription: 'Description',
      fieldNotes: 'Notes',
      confidence: '{n}% confident',
      current: 'Current',
      suggested: 'Suggested',
      reasonLabel: 'Why',
      uncategorized: 'Uncategorized',
      noPayee: 'No payee',
      noNotes: 'No notes',
      noGroup: 'No group',
      newCategoryValue: 'New category “{name}” ({group})',
      newPayeeValue: 'New payee “{name}”',
      accept: 'Accept',
      accepting: 'Applying…',
      decline: 'Decline',
      declining: 'Declining…',
      edit: 'Change…',
      cancelEdit: 'Cancel change',
      feedbackLabel: 'Feedback (optional)',
      feedbackPlaceholder: 'Why is this right or wrong? Your note is stored and used in future analyses.',
      acceptedToast: 'Suggestion applied',
      changedToast: 'This transaction was changed in the meantime, so nothing was applied. The card now shows its current value; accept again to replace it.',
      declinedToast: 'Suggestion declined',
      analyzedToast: 'Analysis finished: {count} new suggestions',
      correctCategory: 'Apply this category instead',
      correctPayee: 'Apply this payee instead',
      correctText: 'Apply this text instead',
      keepNewCategory: 'Create new category “{name}”',
      keepNewPayee: 'Create new payee “{name}”',
      decidedAccepted: 'Accepted',
      decidedDeclined: 'Declined',
      appliedValue: 'Applied',
      declinedValue: 'Declined suggestion',
      historyHint: 'Every decision here is stored in this workspace and the most relevant ones are sent to the AI with the next analysis as examples.',
      settingsTitle: 'Analysis settings',
      agent: 'AI agent',
      agentDefault: 'Default agent (my default, or my first agent)',
      agentManagedHint: 'On this instance the workspace assistant answers automatically.',
      agentUnavailable: 'Current agent (unavailable)',
      agentNone: 'No agent is available yet. Create an agent with an AI provider in Securo first.',
      openAgents: 'Open AI agents',
      maxTransactions: 'Transactions per run',
      maxTransactionsHint: '1 to 25. Smaller batches answer faster and more carefully.',
      lookbackDays: 'Look back (days)',
      minConfidence: 'Minimum confidence',
      aiTimeout: 'AI timeout (seconds)',
      aiTimeoutHint: '10 to 600. Raise it when your AI provider answers slowly.',
      includeCategorized: 'Also review transactions that already have a category, payee and description',
      fieldsLabel: 'Fields the AI may suggest',
      guidance: 'Instructions for the AI',
      guidancePlaceholder: 'For example: “Use the category Subscriptions for all streaming services. Never touch descriptions of transfers. Payee should be the shop name without card numbers.”',
      saveSettings: 'Save settings',
      saving: 'Saving…',
      settingsSaved: 'Settings saved',
      settingsConflict: 'The settings changed in another window. Reloaded the latest values — please try again.',
      scheduleTitle: 'Automatic analysis',
      scheduleBody: 'Choose when the optional “Scheduled analysis” connection reviews new transactions. Manual analysis from the button above always works.',
      scheduleEnabled: 'Run automatic analyses',
      scheduleCron: 'Cron expression',
      scheduleCronHint: 'Five fields: minute hour day month weekday. Examples: “0 2 * * *” every day at 02:00, “*/30 9-17 * * 1-5” every 30 minutes on weekdays.',
      scheduleNextRuns: 'Next runs ({tz}):',
      scheduleNoNextRuns: 'No next run in the workspace timezone ({tz}).',
      schedulePreviewLoading: 'Checking the schedule…',
      scheduleWindowToggle: 'Only run inside a processing window',
      scheduleWindowStart: 'Window start',
      scheduleWindowEnd: 'Window end',
      scheduleWindowHint: 'Start is included, end is excluded. If the end is earlier than the start, the window runs overnight (for example 22:00 to 06:00).',
      scheduleLoopHint: 'Without a window, each cron time starts one analysis batch. With a window, a cron time inside it starts a loop that keeps analyzing batch after batch until no eligible transactions are left or the window closes. If the cron field is empty, the plugin analyzes whenever the window is open.',
      scheduleSave: 'Save schedule',
      scheduleSaved: 'Schedule saved',
      scheduleConflict: 'The schedule changed in another window. Reloaded the latest values — please try again.',
      scheduleInvalidCron: 'That cron expression is not valid. Use five fields, for example “0 2 * * *”.',
      scheduleInvalidWindow: 'Enter a start and an end time (HH:MM) that are different.',
      scheduleNeedsTrigger: 'Set a cron expression, a processing window, or both.',
      scheduleErrorGeneric: 'The schedule is not valid.',
      scheduleStatusTitle: 'Status',
      scheduleNoStatus: 'No automatic run has been scheduled yet.',
      scheduleStatusDisabled: 'Automatic analysis is turned off.',
      scheduleStatusWaiting: 'Waiting for the next run at {when}.',
      scheduleStatusInWindow: 'Processing inside the current window; batches continue on the next round.',
      scheduleStatusRetry: 'Paused until {when} after an error: {error}',
      scheduleStatusError: 'Paused until the next trigger: {error}',
      scheduleStatusIdle: 'Idle.',
      scheduleNextRun: 'Next run: {when}',
      scheduleTimezone: 'Workspace timezone: {tz}',
      scheduleLastCycle: 'Last window cycle ({when}): {batches} batches, {scanned} transactions checked, {suggested} suggestions',
      scheduleConnectionNote: 'Automatic runs need the optional “Scheduled analysis” connection. Add it under Connections; the plugin then follows the schedule above in your workspace timezone.',
      openConnections: 'Open connections',
      loadFailed: 'The page could not load its data: {error}',
      retry: 'Retry',
      defaultAgent: 'default',
      settingsSavedShort: 'Saved',
      privacyNote: 'Amounts are hidden while privacy mode is on.',
    },
    de: {
      title: 'Transaktionsvorschläge',
      subtitle: 'Der KI-Agent deines Workspace prüft Transaktionen und schlägt bessere Kategorien, Empfänger, Beschreibungen oder Notizen vor. Du entscheidest, was übernommen wird – dein Feedback fließt in die nächste Prüfung ein.',
      analyze: 'Transaktionen analysieren',
      analyzing: 'Analysiere…',
      lastRun: 'Letzter Lauf {when}: {suggested} Vorschläge aus {scanned} Transaktionen',
      lastRunFailed: 'Letzter Lauf fehlgeschlagen: {error}',
      neverRun: 'Es lief noch keine Analyse.',
      readOnly: 'Du hast nur Lesezugriff auf diesen Workspace. Du kannst Vorschläge und den Verlauf ansehen, aber Annehmen, Ablehnen und Analysieren brauchen Bearbeitungsrechte.',
      tabPending: 'Offen',
      tabHistory: 'Verlauf',
      tabSettings: 'Einstellungen',
      pendingEmptyTitle: 'Nichts offen',
      pendingEmptyBody: 'Starte eine Analyse, damit der KI-Agent aktuelle Transaktionen durchsieht. Seine Vorschläge erscheinen hier und du kannst sie annehmen, korrigieren oder ablehnen.',
      historyEmptyTitle: 'Noch keine Entscheidungen',
      historyEmptyBody: 'Angenommene und abgelehnte Vorschläge erscheinen hier zusammen mit deinem Feedback.',
      fieldCategory: 'Kategorie',
      fieldPayee: 'Empfänger',
      fieldDescription: 'Beschreibung',
      fieldNotes: 'Notiz',
      confidence: '{n}% sicher',
      current: 'Aktuell',
      suggested: 'Vorschlag',
      reasonLabel: 'Begründung',
      uncategorized: 'Ohne Kategorie',
      noPayee: 'Kein Empfänger',
      noNotes: 'Keine Notiz',
      noGroup: 'Keine Gruppe',
      newCategoryValue: 'Neue Kategorie „{name}“ ({group})',
      newPayeeValue: 'Neuer Empfänger „{name}“',
      accept: 'Annehmen',
      accepting: 'Übernehme…',
      decline: 'Ablehnen',
      declining: 'Lehne ab…',
      edit: 'Ändern…',
      cancelEdit: 'Änderung verwerfen',
      feedbackLabel: 'Feedback (optional)',
      feedbackPlaceholder: 'Warum ist der Vorschlag richtig oder falsch? Deine Notiz wird gespeichert und in künftigen Analysen verwendet.',
      acceptedToast: 'Vorschlag übernommen',
      changedToast: 'Die Transaktion wurde inzwischen geändert, daher wurde nichts übernommen. Die Karte zeigt jetzt den aktuellen Wert; nimm den Vorschlag erneut an, um ihn zu ersetzen.',
      declinedToast: 'Vorschlag abgelehnt',
      analyzedToast: 'Analyse fertig: {count} neue Vorschläge',
      correctCategory: 'Stattdessen diese Kategorie übernehmen',
      correctPayee: 'Stattdessen diesen Empfänger übernehmen',
      correctText: 'Stattdessen diesen Text übernehmen',
      keepNewCategory: 'Neue Kategorie „{name}“ anlegen',
      keepNewPayee: 'Neuen Empfänger „{name}“ anlegen',
      decidedAccepted: 'Angenommen',
      decidedDeclined: 'Abgelehnt',
      appliedValue: 'Übernommen',
      declinedValue: 'Abgelehnter Vorschlag',
      historyHint: 'Jede Entscheidung wird in diesem Workspace gespeichert. Die wichtigsten Beispiele gehen bei der nächsten Analyse an die KI, damit sie daraus lernt.',
      settingsTitle: 'Analyse-Einstellungen',
      agent: 'KI-Agent',
      agentDefault: 'Standard-Agent (mein Standard oder mein erster Agent)',
      agentManagedHint: 'Auf dieser Instanz antwortet automatisch der Workspace-Assistent.',
      agentUnavailable: 'Bisheriger Agent (nicht verfügbar)',
      agentNone: 'Es ist noch kein Agent verfügbar. Lege zuerst in Securo einen Agenten mit einem KI-Anbieter an.',
      openAgents: 'KI-Agenten öffnen',
      maxTransactions: 'Transaktionen pro Lauf',
      maxTransactionsHint: '1 bis 25. Kleinere Stapel antworten schneller und sorgfältiger.',
      lookbackDays: 'Zeitraum (Tage)',
      minConfidence: 'Mindestsicherheit',
      aiTimeout: 'KI-Zeitlimit (Sekunden)',
      aiTimeoutHint: '10 bis 600. Erhöhe den Wert, wenn dein KI-Anbieter langsam antwortet.',
      includeCategorized: 'Auch Transaktionen prüfen, die schon Kategorie, Empfänger und Beschreibung haben',
      fieldsLabel: 'Felder, die die KI vorschlagen darf',
      guidance: 'Anweisungen für die KI',
      guidancePlaceholder: 'Zum Beispiel: „Nutze die Kategorie Abos für alle Streamingdienste. Beschreibungen von Überweisungen nie ändern. Empfänger ist der Ladenname ohne Kartennummern.“',
      saveSettings: 'Einstellungen speichern',
      saving: 'Speichere…',
      settingsSaved: 'Einstellungen gespeichert',
      settingsConflict: 'Die Einstellungen wurden in einem anderen Fenster geändert. Die neuesten Werte wurden geladen – bitte versuche es erneut.',
      scheduleTitle: 'Automatische Analyse',
      scheduleBody: 'Lege fest, wann die optionale Verbindung „Geplante Analyse“ neue Transaktionen prüft. Eine manuelle Analyse über den Button oben funktioniert jederzeit.',
      scheduleEnabled: 'Automatische Analysen ausführen',
      scheduleCron: 'Cron-Ausdruck',
      scheduleCronHint: 'Fünf Felder: Minute Stunde Tag Monat Wochentag. Beispiele: „0 2 * * *“ täglich um 02:00, „*/30 9-17 * * 1-5“ alle 30 Minuten an Werktagen.',
      scheduleNextRuns: 'Nächste Läufe ({tz}):',
      scheduleNoNextRuns: 'Kein nächster Lauf in der Workspace-Zeitzone ({tz}).',
      schedulePreviewLoading: 'Zeitplan wird geprüft…',
      scheduleWindowToggle: 'Nur in einem Zeitfenster laufen',
      scheduleWindowStart: 'Fensterbeginn',
      scheduleWindowEnd: 'Fensterende',
      scheduleWindowHint: 'Der Beginn zählt dazu, das Ende nicht. Liegt das Ende vor dem Beginn, läuft das Fenster über Nacht (zum Beispiel 22:00 bis 06:00).',
      scheduleLoopHint: 'Ohne Zeitfenster startet jede Cron-Zeit einen Analyse-Stapel. Mit Zeitfenster startet eine Cron-Zeit darin eine Schleife, die Stapel für Stapel prüft, bis keine offenen Transaktionen mehr da sind oder das Fenster endet. Ist das Cron-Feld leer, prüft das Plugin, solange das Fenster offen ist.',
      scheduleSave: 'Zeitplan speichern',
      scheduleSaved: 'Zeitplan gespeichert',
      scheduleConflict: 'Der Zeitplan wurde in einem anderen Fenster geändert. Die neuesten Werte wurden geladen – bitte versuche es erneut.',
      scheduleInvalidCron: 'Der Cron-Ausdruck ist ungültig. Nutze fünf Felder, zum Beispiel „0 2 * * *“.',
      scheduleInvalidWindow: 'Gib Beginn und Ende (HH:MM) an; sie müssen sich unterscheiden.',
      scheduleNeedsTrigger: 'Lege einen Cron-Ausdruck, ein Zeitfenster oder beides fest.',
      scheduleErrorGeneric: 'Der Zeitplan ist ungültig.',
      scheduleStatusTitle: 'Status',
      scheduleNoStatus: 'Es wurde noch kein automatischer Lauf geplant.',
      scheduleStatusDisabled: 'Automatische Analysen sind ausgeschaltet.',
      scheduleStatusWaiting: 'Wartet auf den nächsten Lauf um {when}.',
      scheduleStatusInWindow: 'Verarbeitet im aktuellen Zeitfenster; die Stapel laufen in der nächsten Runde weiter.',
      scheduleStatusRetry: 'Pausiert bis {when} nach einem Fehler: {error}',
      scheduleStatusError: 'Pausiert bis zum nächsten Auslöser: {error}',
      scheduleStatusIdle: 'Bereit.',
      scheduleNextRun: 'Nächster Lauf: {when}',
      scheduleTimezone: 'Workspace-Zeitzone: {tz}',
      scheduleLastCycle: 'Letzter Fensterlauf ({when}): {batches} Stapel, {scanned} Transaktionen geprüft, {suggested} Vorschläge',
      scheduleConnectionNote: 'Automatische Läufe brauchen die optionale Verbindung „Geplante Analyse“. Füge sie unter „Verbindungen“ hinzu; das Plugin folgt dann dem Zeitplan oben in deiner Workspace-Zeitzone.',
      openConnections: 'Verbindungen öffnen',
      loadFailed: 'Die Seite konnte ihre Daten nicht laden: {error}',
      retry: 'Erneut versuchen',
      defaultAgent: 'Standard',
      settingsSavedShort: 'Gespeichert',
      privacyNote: 'Beträge sind im Privatsphäre-Modus ausgeblendet.',
    },
  }

  var state = {
    context: null,
    loading: true,
    loadError: null,
    tab: 'pending',
    suggestions: [],
    runs: [],
    settings: null,
    settingsVersion: null,
    agentInfo: null,
    agentsError: null,
    categories: [],
    groups: [],
    payees: [],
    busy: null,
    feedback: {},
    edits: {},
    analyzeError: null,
    draft: null,
    schedule: null,
    scheduleVersion: null,
    scheduleDraft: null,
    scheduleState: null,
    schedulePreview: null,
  }

  var previewTimer = null
  var previewSeq = 0

  function lang() {
    var code = (state.context && state.context.lang) || 'en'
    return String(code).toLowerCase().indexOf('de') === 0 ? 'de' : 'en'
  }

  function t(key, vars) {
    var table = STRINGS[lang()] || STRINGS.en
    var text = table[key] !== undefined ? table[key] : (STRINGS.en[key] !== undefined ? STRINGS.en[key] : key)
    if (vars) {
      Object.keys(vars).forEach(function (name) {
        text = text.replace(new RegExp('\\{' + name + '\\}', 'g'), String(vars[name]))
      })
    }
    return text
  }

  function el(tag, attrs) {
    var node = document.createElement(tag)
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        var value = attrs[key]
        if (key === 'class') node.className = value
        else if (key === 'text') node.textContent = value
        else if (key.indexOf('on') === 0 && typeof value === 'function') {
          node.addEventListener(key.slice(2).toLowerCase(), value)
        } else if (value === true) node.setAttribute(key, '')
        else if (value !== false && value !== null && value !== undefined) node.setAttribute(key, String(value))
      })
    }
    for (var i = 2; i < arguments.length; i++) append(node, arguments[i])
    return node
  }

  function append(node, child) {
    if (child === null || child === undefined || child === false) return
    if (Array.isArray(child)) {
      child.forEach(function (item) { append(node, item) })
      return
    }
    node.appendChild(typeof child === 'string' || typeof child === 'number' ? document.createTextNode(String(child)) : child)
  }

  function canWrite() {
    return !!(state.context && state.context.canWrite)
  }

  function pluginId() {
    return (state.context && state.context.page && state.context.page.pluginId) || ''
  }

  function formatDateTime(iso) {
    if (!iso) return ''
    try {
      var date = new Date(iso)
      if (isNaN(date.getTime())) return String(iso)
      var loc = lang() === 'de' ? 'de-DE' : 'en-US'
      return date.toLocaleString(loc, { dateStyle: 'medium', timeStyle: 'short' })
    } catch (err) {
      return String(iso)
    }
  }

  function formatMoney(tx) {
    if (!tx) return ''
    if (state.context && state.context.privacyMode) return '•••••'
    var currency = tx.currency ? ' ' + tx.currency : ''
    return String(tx.amount) + currency
  }

  function fieldLabel(field) {
    if (field === 'category') return t('fieldCategory')
    if (field === 'payee') return t('fieldPayee')
    if (field === 'description') return t('fieldDescription')
    return t('fieldNotes')
  }

  function currentLabel(s) {
    var c = s.current || {}
    if (s.field === 'category') {
      if (!c.category_id && !c.category_name) return t('uncategorized')
      return (c.category_name || '?') + (c.group_name ? ' (' + c.group_name + ')' : '')
    }
    if (s.field === 'payee') return c.payee_name || t('noPayee')
    if (s.field === 'notes') return c.value || t('noNotes')
    return c.value || '—'
  }

  function proposedLabel(field, p) {
    p = p || {}
    if (field === 'category') {
      if (p.kind === 'new') return t('newCategoryValue', { name: p.name || '?', group: p.group_name || t('noGroup') })
      return (p.category_name || '?') + (p.group_name ? ' (' + p.group_name + ')' : '')
    }
    if (field === 'payee') {
      if (p.kind === 'new') return t('newPayeeValue', { name: p.payee_name || '?' })
      return p.payee_name || '?'
    }
    return p.value || '—'
  }

  function normalizeSettings(raw) {
    raw = raw && typeof raw === 'object' ? raw : {}
    var fields = Array.isArray(raw.fields) ? raw.fields.filter(function (f) { return FIELDS.indexOf(f) !== -1 }) : []
    if (!fields.length) fields = FIELDS.slice()
    var num = function (value, fallback, low, high) {
      var n = Number(value)
      if (!isFinite(n)) return fallback
      return Math.max(low, Math.min(high, Math.round(n)))
    }
    return {
      agent_id: typeof raw.agent_id === 'string' && raw.agent_id ? raw.agent_id : null,
      max_transactions: num(raw.max_transactions, 12, 1, 25),
      lookback_days: num(raw.lookback_days, 60, 1, 365),
      min_confidence: num(raw.min_confidence, 60, 0, 100),
      include_categorized: raw.include_categorized !== false,
      fields: fields,
      guidance: typeof raw.guidance === 'string' ? raw.guidance.slice(0, 2000) : '',
      ai_timeout_seconds: num(raw.ai_timeout_seconds, 45, 10, 600),
    }
  }

  function cloneSettings(settings) {
    return Object.assign({}, settings, { fields: (settings.fields || []).slice() })
  }

  function normalizeSchedule(raw) {
    raw = raw && typeof raw === 'object' ? raw : {}
    var has = Object.prototype.hasOwnProperty
    return {
      enabled: raw.enabled !== false,
      cron: typeof raw.cron === 'string' ? raw.cron.trim().slice(0, 120) : '0 2 * * *',
      window_enabled: raw.window_enabled === true,
      window_start: has.call(raw, 'window_start') && typeof raw.window_start === 'string' ? raw.window_start.trim() : '22:00',
      window_end: has.call(raw, 'window_end') && typeof raw.window_end === 'string' ? raw.window_end.trim() : '06:00',
    }
  }

  function cloneSchedule(schedule) {
    return Object.assign({}, schedule)
  }

  // --- context from the host -------------------------------------------------

  function applyContext(ctx) {
    state.context = ctx || {}
    var root = document.documentElement
    root.setAttribute('lang', state.context.lang || 'en')
    root.setAttribute('dir', state.context.dir || 'ltr')
    var theme = state.context.theme || {}
    root.classList.toggle('dark', theme.mode === 'dark')
    var tokens = theme.tokens || {}
    Object.keys(tokens).forEach(function (name) {
      if (tokens[name]) root.style.setProperty(name, tokens[name])
    })
    if (!state.draft && state.settings) state.draft = cloneSettings(state.settings)
    if (!state.scheduleDraft && state.schedule) state.scheduleDraft = cloneSchedule(state.schedule)
    render()
  }

  bridge.onContext(applyContext)
  bridge.autoResize()

  bridge.ready.then(function () {
    loadAll(false)
  }).catch(function (err) {
    state.loading = false
    state.loadError = err && err.message ? err.message : String(err)
    render()
  })

  // --- loading ---------------------------------------------------------------

  function flattenGroups(groupsRaw) {
    var groups = []
    var categories = []
    ;(Array.isArray(groupsRaw) ? groupsRaw : []).forEach(function (group) {
      if (!group || !group.id) return
      var hiddenGroup = !!group.is_hidden
      if (!hiddenGroup) groups.push({ id: group.id, name: group.name || '?' })
      ;(group.categories || []).forEach(function (cat) {
        if (!cat || !cat.id) return
        if (hiddenGroup || cat.is_hidden || cat.is_ignored || cat.treat_as_transfer) return
        categories.push({
          id: cat.id,
          name: cat.name || '?',
          group_id: cat.group_id || group.id,
          group_name: hiddenGroup ? '' : (group.name || ''),
        })
      })
    })
    categories.sort(function (a, b) {
      return (a.group_name || '').localeCompare(b.group_name || '') || a.name.localeCompare(b.name)
    })
    return { groups: groups, categories: categories }
  }

  // One list returns at most this many records, the lowest keys first.
  var LIST_LIMIT = 500

  // Every suggestion, also beyond one list. The keys start with their creation
  // time, so a full list is read again in narrower time prefixes until each
  // part fits (the plugin's `store_list_all` does the same).
  async function listSuggestions() {
    var base = 'sug_'
    var rows = (await bridge.store.list('suggestions', { limit: LIST_LIMIT })) || []
    if (rows.length < LIST_LIMIT) return rows
    var first = rows.find(function (r) { return String(r.key).indexOf(base) === 0 })
    var low = first ? String(first.key) : base
    var tomorrow = new Date(Date.now() + 24 * 60 * 60 * 1000)
    var high = base + tomorrow.toISOString().slice(0, 19).replace(/[-:]/g, '')

    async function narrow(prefix) {
      var found = []
      // The date and the time are digits, with one "T" between them.
      var chars = prefix.length === base.length + 8 ? 'T' : '0123456789'
      for (var i = 0; i < chars.length; i++) {
        var child = prefix + chars[i]
        if (child < low.slice(0, child.length) || child > high.slice(0, child.length)) continue
        var part = (await bridge.store.list('suggestions', { prefix: child, limit: LIST_LIMIT })) || []
        found = found.concat(part.length >= LIST_LIMIT && child.length < high.length ? await narrow(child) : part)
      }
      return found
    }
    return narrow(base)
  }

  // The newest run first. The store lists the oldest first, so all of the kept
  // runs (200) have to be read to find it.
  async function listRuns() {
    var rows = (await bridge.store.list('runs', { limit: LIST_LIMIT })) || []
    return rows
      .map(function (r) { return r && r.data })
      .filter(Boolean)
      .sort(function (a, b) { return String(b.started_at || '').localeCompare(String(a.started_at || '')) })
  }

  async function loadAll(silent) {
    if (!silent) {
      state.loading = true
      state.loadError = null
      render()
    }
    try {
      // The plugin's own records are the page: when they can't be read it says
      // so, instead of looking empty or offering default settings to save. A
      // record that doesn't exist yet reads as null and is no error.
      var results = await Promise.all([
        bridge.store.get('settings', 'config'),
        listSuggestions(),
        listRuns(),
        bridge.api.get('/api/category-groups').catch(function () { return [] }),
        bridge.api.get('/api/payees').catch(function () { return [] }),
        bridge.api.get('/api/plugin-ai/agents').catch(function (err) {
          state.agentsError = err && err.message ? err.message : String(err)
          return null
        }),
        bridge.store.get('settings', 'schedule'),
        bridge.store.get('schedule', 'state').catch(function () { return null }),
      ])
      var settingsRecord = results[0]
      state.settings = normalizeSettings(settingsRecord && settingsRecord.data)
      state.settingsVersion = settingsRecord ? settingsRecord.version : null
      state.draft = cloneSettings(state.settings)
      state.suggestions = (results[1] || []).map(function (r) { return r && r.data }).filter(Boolean)
      state.runs = results[2]
      var flattened = flattenGroups(results[3])
      state.groups = flattened.groups
      state.categories = flattened.categories
      state.payees = (Array.isArray(results[4]) ? results[4] : [])
        .filter(function (p) { return p && p.id && p.name })
        .map(function (p) { return { id: p.id, name: p.name } })
        .sort(function (a, b) { return a.name.localeCompare(b.name) })
      state.agentInfo = results[5]
      var scheduleRecord = results[6]
      state.schedule = normalizeSchedule(scheduleRecord && scheduleRecord.data)
      state.scheduleVersion = scheduleRecord ? scheduleRecord.version : null
      state.scheduleDraft = cloneSchedule(state.schedule)
      state.scheduleState = results[7] && results[7].data ? results[7].data : null
      state.schedulePreview = null
      state.loading = false
      state.loadError = null
      render()
      refreshSchedulePreview()
    } catch (err) {
      state.loading = false
      state.loadError = err && err.message ? err.message : String(err)
      render()
    }
  }

  // --- actions ---------------------------------------------------------------

  function pendingSuggestions() {
    return state.suggestions
      .filter(function (s) { return s.status === 'pending' })
      .sort(function (a, b) {
        return String(b.created_at || '').localeCompare(String(a.created_at || '')) || (b.confidence || 0) - (a.confidence || 0)
      })
  }

  function decidedSuggestions() {
    return state.suggestions
      .filter(function (s) { return s.status !== 'pending' })
      .sort(function (a, b) { return String(b.decided_at || '').localeCompare(String(a.decided_at || '')) })
  }

  function latestRun() {
    return state.runs.length ? state.runs[0] : null
  }

  function replaceSuggestion(updated) {
    if (!updated || !updated.id) return
    state.suggestions = state.suggestions.map(function (s) { return s.id === updated.id ? updated : s })
    delete state.edits[updated.id]
    delete state.feedback[updated.id]
  }

  async function runAnalyze() {
    if (state.busy || !canWrite()) return
    state.busy = 'analyze'
    state.analyzeError = null
    state.tab = 'pending'
    render()
    try {
      var result = await bridge.action.call('analyze', {})
      var run = result && result.run ? result.run : {}
      bridge.toast(t('analyzedToast', { count: run.suggested || 0 }), 'success')
      await loadAll(true)
    } catch (err) {
      state.analyzeError = err && err.message ? err.message : String(err)
      bridge.toast(state.analyzeError, 'error')
      try {
        state.runs = await listRuns()
      } catch (ignored) { /* the error banner already says what happened */ }
    } finally {
      state.busy = null
      render()
    }
  }

  function finalProposal(s) {
    var edit = state.edits[s.id]
    if (!edit || !edit.open) return s.proposed
    if (s.field === 'category') {
      if (s.proposed.kind === 'new' && edit.choice === '__new__') return s.proposed
      var cat = state.categories.find(function (c) { return c.id === edit.choice })
      if (!cat) return s.proposed
      return { kind: 'existing', category_id: cat.id, category_name: cat.name, group_id: cat.group_id, group_name: cat.group_name }
    }
    if (s.field === 'payee') {
      if (s.proposed.kind === 'new' && edit.choice === '__new__') return s.proposed
      var payee = state.payees.find(function (p) { return p.id === edit.choice })
      if (!payee) return s.proposed
      return { kind: 'existing', payee_id: payee.id, payee_name: payee.name }
    }
    var value = String(edit.value || '').trim()
    return value ? { value: value } : s.proposed
  }

  function restoreSuggestion(original, edit, feedback) {
    replaceSuggestion(original)
    if (edit) state.edits[original.id] = edit
    if (feedback) state.feedback[original.id] = feedback
  }

  async function acceptSuggestion(s) {
    if (state.busy || !canWrite()) return
    var proposal = finalProposal(s)
    var feedback = state.feedback[s.id] || ''
    var edit = state.edits[s.id] ? Object.assign({}, state.edits[s.id]) : null
    // Act on the card at once; the action call still has to finish on the
    // server, and an error puts the card back exactly as it was.
    var optimistic = Object.assign({}, s, {
      status: 'accepted', proposed: proposal, feedback: feedback.trim(),
      decided_at: new Date().toISOString(), applied: true,
    })
    state.busy = s.id + ':accept'
    replaceSuggestion(optimistic)
    render()
    try {
      var result = await bridge.action.call('apply', {
        suggestion_id: s.id,
        proposed: proposal,
        feedback: feedback,
      })
      if (result && result.changed && result.suggestion) {
        restoreSuggestion(result.suggestion, edit, feedback)
        bridge.toast(t('changedToast'), 'info')
        return
      }
      replaceSuggestion(result && result.suggestion ? result.suggestion : optimistic)
      bridge.toast(t('acceptedToast'), 'success')
    } catch (err) {
      restoreSuggestion(s, edit, feedback)
      bridge.toast(err && err.message ? err.message : String(err), 'error')
    } finally {
      state.busy = null
      render()
    }
  }

  async function declineSuggestion(s) {
    if (state.busy || !canWrite()) return
    var feedback = state.feedback[s.id] || ''
    var edit = state.edits[s.id] ? Object.assign({}, state.edits[s.id]) : null
    var optimistic = Object.assign({}, s, {
      status: 'declined', feedback: feedback.trim(),
      decided_at: new Date().toISOString(), applied: false,
    })
    state.busy = s.id + ':decline'
    replaceSuggestion(optimistic)
    render()
    try {
      var result = await bridge.action.call('decline', {
        suggestion_id: s.id,
        feedback: feedback,
      })
      replaceSuggestion(result && result.suggestion ? result.suggestion : optimistic)
      bridge.toast(t('declinedToast'), 'success')
    } catch (err) {
      restoreSuggestion(s, edit, feedback)
      bridge.toast(err && err.message ? err.message : String(err), 'error')
    } finally {
      state.busy = null
      render()
    }
  }

  function toggleEdit(s) {
    if (state.edits[s.id] && state.edits[s.id].open) {
      delete state.edits[s.id]
    } else if (s.field === 'category') {
      state.edits[s.id] = { open: true, choice: s.proposed.kind === 'existing' ? s.proposed.category_id : '__new__' }
    } else if (s.field === 'payee') {
      state.edits[s.id] = { open: true, choice: s.proposed.kind === 'existing' ? s.proposed.payee_id : '__new__' }
    } else {
      state.edits[s.id] = { open: true, value: s.proposed.value || '' }
    }
    render()
  }

  async function saveSettings() {
    if (state.busy || !canWrite()) return
    state.busy = 'settings'
    render()
    var draft = normalizeSettings(state.draft)
    try {
      var options = state.settingsVersion !== null && state.settingsVersion !== undefined
        ? { expectedVersion: state.settingsVersion }
        : undefined
      var saved = await bridge.store.put('settings', 'config', draft, options)
      state.settings = draft
      state.settingsVersion = saved && saved.version !== undefined ? saved.version : state.settingsVersion
      state.draft = cloneSettings(draft)
      bridge.toast(t('settingsSaved'), 'success')
    } catch (err) {
      var message = err && err.message ? err.message : String(err)
      bridge.toast(/version/i.test(message) ? t('settingsConflict') : message, 'error')
      try {
        var record = await bridge.store.get('settings', 'config')
        if (record) {
          state.settings = normalizeSettings(record.data)
          state.settingsVersion = record.version
          state.draft = cloneSettings(state.settings)
        }
      } catch (ignored) { /* keep what the person typed */ }
    } finally {
      state.busy = null
      render()
    }
  }

  function scheduleErrorLabel(code) {
    if (code === 'invalid_cron') return t('scheduleInvalidCron')
    if (code === 'invalid_window') return t('scheduleInvalidWindow')
    if (code === 'needs_trigger') return t('scheduleNeedsTrigger')
    return code || t('scheduleErrorGeneric')
  }

  function scheduleTimezone() {
    return (state.scheduleState && state.scheduleState.timezone) ||
      (state.schedulePreview && state.schedulePreview.timezone) || null
  }

  function formatInTimeZone(iso, tz) {
    if (!iso) return ''
    try {
      var date = new Date(iso)
      if (isNaN(date.getTime())) return String(iso)
      if (!tz) return formatDateTime(iso)
      var loc = lang() === 'de' ? 'de-DE' : 'en-US'
      return new Intl.DateTimeFormat(loc, { dateStyle: 'medium', timeStyle: 'short', timeZone: tz }).format(date)
    } catch (err) {
      return formatDateTime(iso)
    }
  }

  function schedulePreviewNodes() {
    var preview = state.schedulePreview
    if (!preview) return [el('span', { class: 'field-hint', text: t('schedulePreviewLoading') })]
    var tz = preview.timezone || scheduleTimezone() || 'UTC'
    if (!preview.ok) {
      return [el('span', { class: 'field-hint schedule-error', text: scheduleErrorLabel(preview.error) })]
    }
    var runs = preview.next_runs || []
    if (!runs.length) {
      return [el('span', { class: 'field-hint', text: t('scheduleNoNextRuns', { tz: tz }) })]
    }
    var labels = runs.map(function (run) { return run.local || formatInTimeZone(run.at, tz) })
    return [
      el('span', { class: 'field-hint', text: t('scheduleNextRuns', { tz: tz }) }),
      el('span', { class: 'schedule-runs', text: labels.join(' · ') }),
    ]
  }

  function updateSchedulePreviewDom() {
    var node = document.getElementById('schedule-preview')
    if (!node) return
    node.textContent = ''
    append(node, schedulePreviewNodes())
  }

  function refreshSchedulePreview() {
    if (!state.scheduleDraft) return
    var draft = normalizeSchedule(state.scheduleDraft)
    var seq = ++previewSeq
    bridge.action.call('preview_schedule', { schedule: draft }).then(function (result) {
      if (seq !== previewSeq) return
      state.schedulePreview = result || null
      updateSchedulePreviewDom()
    }).catch(function (err) {
      if (seq !== previewSeq) return
      state.schedulePreview = { ok: false, error: err && err.message ? err.message : String(err), next_runs: [] }
      updateSchedulePreviewDom()
    })
  }

  function scheduleDraftChanged() {
    if (previewTimer) clearTimeout(previewTimer)
    previewTimer = setTimeout(refreshSchedulePreview, 300)
  }

  function scheduleStatusText(current) {
    var phase = current.phase
    var tz = current.timezone || scheduleTimezone()
    if (phase === 'disabled') return t('scheduleStatusDisabled')
    if (phase === 'config_error') return t('scheduleStatusError', { error: scheduleErrorLabel(current.last_error) })
    if (phase === 'retry') {
      return t('scheduleStatusRetry', {
        when: formatInTimeZone(current.retry_after || current.next_run_at, tz),
        error: current.last_error || '',
      })
    }
    if (phase === 'in_window') return t('scheduleStatusInWindow')
    if (current.next_run_at) return t('scheduleStatusWaiting', { when: formatInTimeZone(current.next_run_at, tz) })
    return t('scheduleStatusIdle')
  }

  function scheduleStatusNodes() {
    var current = state.scheduleState
    var nodes = [el('span', { class: 'field-label', text: t('scheduleStatusTitle') })]
    if (!current || !current.phase) {
      nodes.push(el('p', { class: 'section-note', text: t('scheduleNoStatus') }))
      return nodes
    }
    var tz = current.timezone || scheduleTimezone()
    nodes.push(el('p', { class: 'section-note', text: scheduleStatusText(current) }))
    if ((current.phase === 'idle' || current.phase === 'in_window') && current.next_run_at) {
      nodes.push(el('p', { class: 'section-note', text: t('scheduleNextRun', { when: formatInTimeZone(current.next_run_at, tz) }) }))
    }
    if (current.timezone) {
      nodes.push(el('p', { class: 'field-hint', text: t('scheduleTimezone', { tz: current.timezone }) }))
    }
    var last = current.last_cycle
    if (last && last.finished_at) {
      nodes.push(el('p', {
        class: 'field-hint',
        text: t('scheduleLastCycle', {
          when: formatInTimeZone(last.finished_at, tz),
          batches: last.batches || 0,
          scanned: last.scanned || 0,
          suggested: last.suggested || 0,
        }),
      }))
    }
    return nodes
  }

  function updateScheduleStatusDom() {
    var node = document.getElementById('schedule-status')
    if (!node) return
    node.textContent = ''
    append(node, scheduleStatusNodes())
  }

  async function refreshScheduleState() {
    try {
      var record = await bridge.store.get('schedule', 'state')
      state.scheduleState = record && record.data ? record.data : null
    } catch (ignored) { /* no state yet */ }
    updateScheduleStatusDom()
  }

  async function saveSchedule() {
    if (state.busy || !canWrite()) return
    state.busy = 'schedule'
    render()
    var draft = normalizeSchedule(state.scheduleDraft)
    try {
      var preview = await bridge.action.call('preview_schedule', { schedule: draft })
      state.schedulePreview = preview || null
      if (!preview || !preview.ok) {
        bridge.toast(scheduleErrorLabel(preview && preview.error), 'error')
        return
      }
      var options = state.scheduleVersion !== null && state.scheduleVersion !== undefined
        ? { expectedVersion: state.scheduleVersion }
        : undefined
      var saved = await bridge.store.put('settings', 'schedule', draft, options)
      state.schedule = draft
      state.scheduleVersion = saved && saved.version !== undefined ? saved.version : state.scheduleVersion
      state.scheduleDraft = cloneSchedule(draft)
      bridge.toast(t('scheduleSaved'), 'success')
      try {
        var record = await bridge.store.get('schedule', 'state')
        state.scheduleState = record && record.data ? record.data : null
      } catch (ignored) { /* the next routine call writes it */ }
    } catch (err) {
      var message = err && err.message ? err.message : String(err)
      bridge.toast(/version/i.test(message) ? t('scheduleConflict') : message, 'error')
      try {
        var latest = await bridge.store.get('settings', 'schedule')
        if (latest) {
          state.schedule = normalizeSchedule(latest.data)
          state.scheduleVersion = latest.version
          state.scheduleDraft = cloneSchedule(state.schedule)
          state.schedulePreview = null
          refreshSchedulePreview()
        }
      } catch (ignored) { /* keep what the person typed */ }
    } finally {
      state.busy = null
      render()
    }
  }

  // --- rendering: pieces ------------------------------------------------------

  function confidenceBadge(value) {
    var n = Number(value) || 0
    var cls = n >= 85 ? 'badge-high' : n >= 70 ? 'badge-mid' : 'badge-low'
    return el('span', { class: 'badge ' + cls, text: t('confidence', { n: n }) })
  }

  function txMeta(s) {
    var tx = s.transaction || {}
    var parts = []
    if (tx.date) parts.push(String(tx.date))
    var money = formatMoney(tx)
    if (money) parts.push(money)
    if (tx.payee_name || tx.payee) parts.push(tx.payee_name || tx.payee)
    if (state.context && state.context.privacyMode) parts.push(t('privacyNote'))
    return parts.join(' · ')
  }

  function feedbackBox(s) {
    var input = el('textarea', {
      class: 'textarea',
      rows: '2',
      id: 'feedback-' + s.id,
      placeholder: t('feedbackPlaceholder'),
      'aria-label': t('feedbackLabel'),
    })
    input.value = state.feedback[s.id] || ''
    input.addEventListener('input', function () { state.feedback[s.id] = input.value })
    return el('div', { class: 'feedback-row' },
      el('label', { class: 'field-label', for: 'feedback-' + s.id, text: t('feedbackLabel') }),
      input
    )
  }

  function categoryEditor(s, edit) {
    var select = el('select', { class: 'select', 'aria-label': t('correctCategory') })
    if (s.proposed.kind === 'new') {
      var keep = el('option', { value: '__new__', text: t('keepNewCategory', { name: s.proposed.name || '?' }) })
      if (edit.choice === '__new__') keep.selected = true
      select.appendChild(keep)
    }
    var byGroup = {}
    state.categories.forEach(function (cat) {
      var key = cat.group_name || t('noGroup')
      if (!byGroup[key]) byGroup[key] = []
      byGroup[key].push(cat)
    })
    Object.keys(byGroup).sort().forEach(function (groupName) {
      var group = el('optgroup', { label: groupName })
      byGroup[groupName].forEach(function (cat) {
        var option = el('option', { value: cat.id, text: cat.name })
        if (edit.choice === cat.id) option.selected = true
        group.appendChild(option)
      })
      select.appendChild(group)
    })
    select.addEventListener('change', function () { edit.choice = select.value })
    var wrap = el('div', { class: 'field-row' },
      el('label', { class: 'field-label', text: t('correctCategory') }),
      select
    )
    if (!state.categories.length) {
      wrap.appendChild(el('span', { class: 'field-hint', text: proposedLabel('category', s.proposed) }))
    }
    return wrap
  }

  function payeeEditor(s, edit) {
    var select = el('select', { class: 'select', 'aria-label': t('correctPayee') })
    if (s.proposed.kind === 'new') {
      var keep = el('option', { value: '__new__', text: t('keepNewPayee', { name: s.proposed.payee_name || '?' }) })
      if (edit.choice === '__new__') keep.selected = true
      select.appendChild(keep)
    }
    state.payees.forEach(function (payee) {
      var option = el('option', { value: payee.id, text: payee.name })
      if (edit.choice === payee.id) option.selected = true
      select.appendChild(option)
    })
    select.addEventListener('change', function () { edit.choice = select.value })
    return el('div', { class: 'field-row' },
      el('label', { class: 'field-label', text: t('correctPayee') }),
      select
    )
  }

  function textEditor(s, edit) {
    var input = s.field === 'notes'
      ? el('textarea', { class: 'textarea', rows: '2', 'aria-label': t('correctText') })
      : el('input', { class: 'input', type: 'text', maxlength: '500', 'aria-label': t('correctText') })
    input.value = edit.value || ''
    input.addEventListener('input', function () { edit.value = input.value })
    return el('div', { class: 'field-row' },
      el('label', { class: 'field-label', text: t('correctText') }),
      input
    )
  }

  function suggestionCard(s) {
    var editable = canWrite()
    var busyAccept = state.busy === s.id + ':accept'
    var busyDecline = state.busy === s.id + ':decline'
    var disabled = !!state.busy
    var edit = state.edits[s.id]
    var editing = !!(edit && edit.open)
    var shownProposal = editing ? finalProposal(s) : s.proposed

    var card = el('article', { class: 'card suggestion', 'data-suggestion-id': s.id },
      el('div', { class: 'suggestion-head' },
        el('div', null,
          el('div', { class: 'tx-title', text: (s.transaction && s.transaction.description) || '—' }),
          el('div', { class: 'tx-meta', text: txMeta(s) })
        ),
        el('div', { class: 'badges' },
          el('span', { class: 'badge badge-field', text: fieldLabel(s.field) }),
          confidenceBadge(s.confidence)
        )
      ),
      el('div', { class: 'diff' },
        el('div', null,
          el('div', { class: 'diff-label', text: t('current') }),
          el('div', { class: 'diff-value', text: currentLabel(s) })
        ),
        el('div', { class: 'diff-arrow', 'aria-hidden': 'true', text: '→' }),
        el('div', null,
          el('div', { class: 'diff-label', text: t('suggested') }),
          el('div', { class: 'diff-value changed', text: proposedLabel(s.field, shownProposal) })
        )
      ),
      s.reason ? el('p', { class: 'reason' }, el('strong', { text: t('reasonLabel') + ': ' }), s.reason) : null
    )

    if (editing) {
      var editor = el('div', { class: 'editor' })
      if (s.field === 'category') editor.appendChild(categoryEditor(s, edit))
      else if (s.field === 'payee') editor.appendChild(payeeEditor(s, edit))
      else editor.appendChild(textEditor(s, edit))
      card.appendChild(editor)
    }

    if (editable) {
      card.appendChild(feedbackBox(s))
      card.appendChild(el('div', { class: 'actions-row' },
        el('button', {
          class: 'btn btn-primary',
          type: 'button',
          disabled: disabled,
          onclick: function () { acceptSuggestion(s) },
        }, busyAccept ? el('span', { class: 'spinner', 'aria-hidden': 'true' }) : null, busyAccept ? t('accepting') : t('accept')),
        el('button', {
          class: 'btn btn-danger',
          type: 'button',
          disabled: disabled,
          onclick: function () { declineSuggestion(s) },
        }, busyDecline ? el('span', { class: 'spinner', 'aria-hidden': 'true' }) : null, busyDecline ? t('declining') : t('decline')),
        (s.field === 'category' || s.field === 'payee' || s.field === 'description' || s.field === 'notes')
          ? el('button', {
              class: 'btn btn-ghost btn-sm',
              type: 'button',
              disabled: disabled,
              onclick: function () { toggleEdit(s) },
            }, editing ? t('cancelEdit') : t('edit'))
          : null
      ))
    }
    return card
  }

  function historyCard(s) {
    var accepted = s.status === 'accepted'
    var tx = s.transaction || {}
    var proposed = s.proposed || {}
    var card = el('article', { class: 'card history-item', 'data-suggestion-id': s.id },
      el('div', { class: 'history-head' },
        el('div', null,
          el('div', { class: 'tx-title', text: tx.description || '—' }),
          el('div', { class: 'tx-meta', text: txMeta(s) + ' · ' + formatDateTime(s.decided_at) })
        ),
        el('div', { class: 'badges' },
          el('span', { class: 'badge badge-field', text: fieldLabel(s.field) }),
          el('span', { class: 'badge ' + (accepted ? 'badge-accepted' : 'badge-declined'), text: accepted ? t('decidedAccepted') : t('decidedDeclined') })
        )
      ),
      el('div', { class: 'diff' },
        el('div', null,
          el('div', { class: 'diff-label', text: t('current') }),
          el('div', { class: 'diff-value', text: currentLabel(s) })
        ),
        el('div', { class: 'diff-arrow', 'aria-hidden': 'true', text: '→' }),
        el('div', null,
          el('div', { class: 'diff-label', text: accepted ? t('appliedValue') : t('declinedValue') }),
          el('div', { class: 'diff-value', text: proposedLabel(s.field, proposed) })
        )
      )
    )
    if (s.feedback) {
      card.appendChild(el('p', { class: 'history-feedback', text: '“' + s.feedback + '”' }))
    }
    return card
  }

  // --- rendering: tabs --------------------------------------------------------

  function pendingTab() {
    // A viewer can still look at what is waiting, read-only.
    var items = pendingSuggestions()
    if (!items.length) {
      return el('div', { class: 'empty' },
        el('p', { class: 'empty-title', text: t('pendingEmptyTitle') }),
        el('p', { text: t('pendingEmptyBody') }),
        canWrite() ? el('button', {
          class: 'btn btn-primary',
          type: 'button',
          disabled: !!state.busy,
          onclick: runAnalyze,
        }, state.busy === 'analyze' ? el('span', { class: 'spinner', 'aria-hidden': 'true' }) : null, state.busy === 'analyze' ? t('analyzing') : t('analyze')) : null
      )
    }
    var stack = el('div', { class: 'stack' })
    items.forEach(function (s) { stack.appendChild(suggestionCard(s)) })
    return stack
  }

  function historyTab() {
    var items = decidedSuggestions()
    if (!items.length) {
      return el('div', { class: 'empty' },
        el('p', { class: 'empty-title', text: t('historyEmptyTitle') }),
        el('p', { text: t('historyEmptyBody') })
      )
    }
    var stack = el('div', { class: 'stack' })
    stack.appendChild(el('p', { class: 'section-note', text: t('historyHint') }))
    items.forEach(function (s) { stack.appendChild(historyCard(s)) })
    return stack
  }

  function settingsTab() {
    var draft = state.draft || normalizeSettings(state.settings)
    var editable = canWrite()
    var busy = state.busy === 'settings'
    var disabled = !editable || !!state.busy
    var card = el('section', { class: 'card settings-card' },
      el('h2', { text: t('settingsTitle') })
    )

    // Agent
    var info = state.agentInfo
    if (info && info.managed) {
      card.appendChild(el('div', { class: 'field-row' },
        el('span', { class: 'field-label', text: t('agent') }),
        el('p', { class: 'section-note', text: t('agentManagedHint') })
      ))
    } else {
      var select = el('select', { class: 'select', id: 'agent-select', disabled: disabled })
      select.appendChild(el('option', { value: '', text: t('agentDefault') }))
      var agents = (info && info.agents) || []
      agents.forEach(function (agent) {
        var label = agent.name + (agent.model ? ' · ' + agent.model : '') + (agent.is_default ? ' (' + t('defaultAgent') + ')' : '')
        var option = el('option', { value: agent.id, text: label })
        if (draft.agent_id === agent.id) option.selected = true
        select.appendChild(option)
      })
      if (draft.agent_id && !agents.some(function (a) { return a.id === draft.agent_id })) {
        var missing = el('option', { value: draft.agent_id, text: t('agentUnavailable') })
        missing.selected = true
        select.appendChild(missing)
      }
      select.addEventListener('change', function () { draft.agent_id = select.value || null })
      var agentField = el('div', { class: 'field-row' },
        el('label', { class: 'field-label', for: 'agent-select', text: t('agent') }),
        select
      )
      if (state.agentsError) {
        agentField.appendChild(el('span', { class: 'field-hint', text: state.agentsError }))
      } else if (info && !agents.length) {
        agentField.appendChild(el('span', { class: 'field-hint', text: t('agentNone') }))
        agentField.appendChild(el('div', null, el('button', {
          class: 'btn btn-sm', type: 'button', onclick: function () { bridge.navigate('/agents') },
        }, t('openAgents'))))
      }
      card.appendChild(agentField)
    }

    var grid = el('div', { class: 'settings-grid' })

    var maxInput = el('input', { class: 'input', id: 'max-transactions', type: 'number', min: '1', max: '25', step: '1', disabled: disabled })
    maxInput.value = String(draft.max_transactions)
    maxInput.addEventListener('input', function () { draft.max_transactions = maxInput.value })
    grid.appendChild(el('div', { class: 'field-row' },
      el('label', { class: 'field-label', for: 'max-transactions', text: t('maxTransactions') }),
      maxInput,
      el('span', { class: 'field-hint', text: t('maxTransactionsHint') })
    ))

    var lookbackInput = el('input', { class: 'input', id: 'lookback-days', type: 'number', min: '1', max: '365', step: '1', disabled: disabled })
    lookbackInput.value = String(draft.lookback_days)
    lookbackInput.addEventListener('input', function () { draft.lookback_days = lookbackInput.value })
    grid.appendChild(el('div', { class: 'field-row' },
      el('label', { class: 'field-label', for: 'lookback-days', text: t('lookbackDays') }),
      lookbackInput
    ))

    var confInput = el('input', { class: 'input', id: 'min-confidence', type: 'number', min: '0', max: '100', step: '5', disabled: disabled })
    confInput.value = String(draft.min_confidence)
    confInput.addEventListener('input', function () { draft.min_confidence = confInput.value })
    grid.appendChild(el('div', { class: 'field-row' },
      el('label', { class: 'field-label', for: 'min-confidence', text: t('minConfidence') }),
      confInput
    ))

    var timeoutInput = el('input', { class: 'input', id: 'ai-timeout', type: 'number', min: '10', max: '600', step: '5', disabled: disabled })
    timeoutInput.value = String(draft.ai_timeout_seconds)
    timeoutInput.addEventListener('input', function () { draft.ai_timeout_seconds = timeoutInput.value })
    grid.appendChild(el('div', { class: 'field-row' },
      el('label', { class: 'field-label', for: 'ai-timeout', text: t('aiTimeout') }),
      timeoutInput,
      el('span', { class: 'field-hint', text: t('aiTimeoutHint') })
    ))
    card.appendChild(grid)

    var includeBox = el('input', { type: 'checkbox', class: 'checkbox', id: 'include-categorized', disabled: disabled })
    includeBox.checked = !!draft.include_categorized
    includeBox.addEventListener('change', function () { draft.include_categorized = includeBox.checked })
    card.appendChild(el('label', { class: 'checkbox-row', for: 'include-categorized' }, includeBox, el('span', { text: t('includeCategorized') })))

    // Fields
    var fieldsWrap = el('div', { class: 'field-row' }, el('span', { class: 'field-label', text: t('fieldsLabel') }))
    var fieldsGrid = el('div', { class: 'checkbox-grid' })
    FIELDS.forEach(function (field) {
      var box = el('input', { type: 'checkbox', class: 'checkbox', id: 'field-' + field, disabled: disabled })
      box.checked = draft.fields.indexOf(field) !== -1
      box.addEventListener('change', function () {
        var next = FIELDS.filter(function (f) {
          if (f === field) return box.checked
          return draft.fields.indexOf(f) !== -1
        })
        if (!next.length) {
          box.checked = true
          return
        }
        draft.fields = next
      })
      fieldsGrid.appendChild(el('label', { class: 'checkbox-row', for: 'field-' + field }, box, el('span', { text: fieldLabel(field) })))
    })
    fieldsWrap.appendChild(fieldsGrid)
    card.appendChild(fieldsWrap)

    var guidance = el('textarea', { class: 'textarea', id: 'guidance', rows: '4', placeholder: t('guidancePlaceholder'), maxlength: '2000', disabled: disabled })
    guidance.value = draft.guidance || ''
    guidance.addEventListener('input', function () { draft.guidance = guidance.value })
    card.appendChild(el('div', { class: 'field-row' },
      el('label', { class: 'field-label', for: 'guidance', text: t('guidance') }),
      guidance
    ))

    card.appendChild(el('div', { class: 'actions-row' },
      editable ? el('button', {
        class: 'btn btn-primary', type: 'button', disabled: disabled, onclick: saveSettings,
      }, busy ? el('span', { class: 'spinner', 'aria-hidden': 'true' }) : null, busy ? t('saving') : t('saveSettings')) : null
    ))

    var schedDraft = state.scheduleDraft || normalizeSchedule(state.schedule)
    state.scheduleDraft = schedDraft
    var scheduleDisabled = !editable || !!state.busy
    var scheduleBusy = state.busy === 'schedule'

    var enabledBox = el('input', { type: 'checkbox', class: 'checkbox', id: 'schedule-enabled', disabled: scheduleDisabled })
    enabledBox.checked = !!schedDraft.enabled
    enabledBox.addEventListener('change', function () {
      schedDraft.enabled = enabledBox.checked
      scheduleDraftChanged()
    })

    var cronInput = el('input', {
      class: 'input input-mono', id: 'schedule-cron', type: 'text', maxlength: '120',
      placeholder: '0 2 * * *', autocomplete: 'off', spellcheck: 'false', disabled: scheduleDisabled,
    })
    cronInput.value = schedDraft.cron || ''
    cronInput.addEventListener('input', function () {
      schedDraft.cron = cronInput.value
      scheduleDraftChanged()
    })

    var windowBox = el('input', { type: 'checkbox', class: 'checkbox', id: 'schedule-window-enabled', disabled: scheduleDisabled })
    windowBox.checked = !!schedDraft.window_enabled
    windowBox.addEventListener('change', function () {
      schedDraft.window_enabled = windowBox.checked
      scheduleDraftChanged()
      render()
    })

    var windowDisabled = scheduleDisabled || !schedDraft.window_enabled
    var windowStartInput = el('input', {
      class: 'input', id: 'schedule-window-start', type: 'time', disabled: windowDisabled,
    })
    windowStartInput.value = schedDraft.window_start || ''
    windowStartInput.addEventListener('input', function () {
      schedDraft.window_start = windowStartInput.value
      scheduleDraftChanged()
    })
    var windowEndInput = el('input', {
      class: 'input', id: 'schedule-window-end', type: 'time', disabled: windowDisabled,
    })
    windowEndInput.value = schedDraft.window_end || ''
    windowEndInput.addEventListener('input', function () {
      schedDraft.window_end = windowEndInput.value
      scheduleDraftChanged()
    })

    var schedule = el('section', { class: 'card settings-card' },
      el('h3', { text: t('scheduleTitle') }),
      el('p', { class: 'section-note', text: t('scheduleBody') }),
      el('label', { class: 'checkbox-row', for: 'schedule-enabled' }, enabledBox, el('span', { text: t('scheduleEnabled') })),
      el('div', { class: 'field-row' },
        el('label', { class: 'field-label', for: 'schedule-cron', text: t('scheduleCron') }),
        cronInput,
        el('span', { class: 'field-hint', text: t('scheduleCronHint') }),
        el('div', { class: 'schedule-preview', id: 'schedule-preview' }, schedulePreviewNodes())
      ),
      el('label', { class: 'checkbox-row', for: 'schedule-window-enabled' }, windowBox, el('span', { text: t('scheduleWindowToggle') })),
      el('div', { class: 'time-row' },
        el('div', { class: 'field-row' },
          el('label', { class: 'field-label', for: 'schedule-window-start', text: t('scheduleWindowStart') }),
          windowStartInput
        ),
        el('div', { class: 'field-row' },
          el('label', { class: 'field-label', for: 'schedule-window-end', text: t('scheduleWindowEnd') }),
          windowEndInput
        )
      ),
      el('span', { class: 'field-hint', text: t('scheduleWindowHint') }),
      el('p', { class: 'section-note', text: t('scheduleLoopHint') }),
      el('div', { class: 'schedule-status-box', id: 'schedule-status' }, scheduleStatusNodes()),
      el('div', { class: 'actions-row' },
        editable ? el('button', {
          class: 'btn btn-primary', type: 'button', disabled: scheduleDisabled, onclick: saveSchedule,
        }, scheduleBusy ? el('span', { class: 'spinner', 'aria-hidden': 'true' }) : null, scheduleBusy ? t('saving') : t('scheduleSave')) : null,
        el('button', {
          class: 'btn btn-sm', type: 'button',
          onclick: function () { bridge.navigate('/plugins/' + pluginId() + '?tab=connections') },
        }, t('openConnections'))
      ),
      el('p', { class: 'field-hint', text: t('scheduleConnectionNote') })
    )

    return el('div', { class: 'stack' }, card, schedule)
  }

  // --- rendering: page ---------------------------------------------------------

  function render() {
    var root = document.getElementById('root')
    if (!root) return
    root.textContent = ''
    var app = el('div', { class: 'app' })
    root.appendChild(app)

    var analyzing = state.busy === 'analyze'
    var header = el('header', { class: 'header' },
      el('div', null,
        el('h1', { class: 'title', text: t('title') }),
        el('p', { class: 'subtitle', text: t('subtitle') })
      ),
      el('div', { class: 'header-actions' },
        canWrite() ? el('button', {
          class: 'btn btn-primary', type: 'button', disabled: !!state.busy, onclick: runAnalyze,
        }, analyzing ? el('span', { class: 'spinner', 'aria-hidden': 'true' }) : null, analyzing ? t('analyzing') : t('analyze')) : null
      )
    )
    app.appendChild(header)

    var run = latestRun()
    var meta = el('div', { class: 'meta-line' })
    if (run && run.status === 'failed') {
      meta.appendChild(el('span', { class: 'badge badge-declined', text: t('lastRunFailed', { error: run.error || '?' }) }))
    } else if (run) {
      meta.appendChild(el('span', {
        text: t('lastRun', {
          when: formatDateTime(run.finished_at || run.started_at),
          suggested: run.suggested || 0,
          scanned: run.scanned || 0,
        }),
      }))
    } else {
      meta.appendChild(el('span', { text: t('neverRun') }))
    }
    app.appendChild(meta)

    if (state.analyzeError) {
      app.appendChild(el('div', { class: 'banner banner-error', role: 'alert' },
        el('strong', { text: '!' }), el('span', { text: state.analyzeError })))
    }
    if (state.context && !canWrite()) {
      app.appendChild(el('div', { class: 'banner', role: 'note' }, el('span', { text: t('readOnly') })))
    }

    if (state.loading) {
      var loading = el('div', { class: 'loading-wrap', 'aria-busy': 'true' })
      loading.appendChild(el('div', { class: 'skeleton skeleton-title' }))
      loading.appendChild(el('div', { class: 'skeleton skeleton-card' }))
      loading.appendChild(el('div', { class: 'skeleton skeleton-card' }))
      app.appendChild(loading)
      return
    }

    if (state.loadError) {
      app.appendChild(el('div', { class: 'empty', role: 'alert' },
        el('p', { class: 'empty-title', text: t('loadFailed', { error: state.loadError }) }),
        el('button', { class: 'btn btn-sm', type: 'button', onclick: function () { loadAll(false) } }, t('retry'))
      ))
      return
    }

    var pendingCount = pendingSuggestions().length
    var historyCount = decidedSuggestions().length
    var tabs = el('div', { class: 'tabs', role: 'tablist' })
    var tabDefs = [
      ['pending', t('tabPending'), pendingCount],
      ['history', t('tabHistory'), historyCount],
      ['settings', t('tabSettings'), null],
    ]
    tabDefs.forEach(function (def) {
      var button = el('button', {
        class: 'tab', type: 'button', role: 'tab', 'aria-selected': state.tab === def[0] ? 'true' : 'false',
        onclick: function () {
          state.tab = def[0]
          if (def[0] === 'settings') {
            refreshScheduleState()
            refreshSchedulePreview()
          }
          render()
        },
      }, def[1], def[2] !== null ? el('span', { class: 'count-pill', text: String(def[2]) }) : null)
      tabs.appendChild(button)
    })
    app.appendChild(tabs)

    var body = state.tab === 'pending' ? pendingTab() : state.tab === 'history' ? historyTab() : settingsTab()
    app.appendChild(body)
  }

  setInterval(function () {
    if (state.tab === 'settings' && state.context && document.visibilityState !== 'hidden') {
      refreshScheduleState()
    }
  }, 30000)

  render()
})()
