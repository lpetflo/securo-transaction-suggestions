// Builds ui/dist/index.js and ui/dist/index.css with no dependencies.
// The SDK (copied from Securo's packages/plugin-sdk) and the page app are
// concatenated into one script; Securo embeds that file inline from the
// pinned release commit and allows only it by hash in the frame's CSP.
//
//   node ui/build.mjs
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const root = dirname(fileURLToPath(import.meta.url))
const sdk = readFileSync(join(root, 'vendor/securo-plugin-sdk.js'), 'utf8')
const app = readFileSync(join(root, 'src/app.js'), 'utf8')

// The frame document embeds the script inline, so a literal closing script
// tag inside either file must never reach it.
for (const [name, source] of [['sdk', sdk], ['app', app]]) {
  if (/<\/script/i.test(source)) {
    throw new Error(`${name} contains a literal </script sequence; escape it before building`)
  }
}

mkdirSync(join(root, 'dist'), { recursive: true })
// The semicolon matters: the SDK ends with `})(window)` and the app starts
// with `(function () {`, which without it parses as calling the SDK's result.
writeFileSync(join(root, 'dist/index.js'), `${sdk.trimEnd()}\n;\n${app.trimEnd()}\n`)
writeFileSync(join(root, 'dist/index.css'), readFileSync(join(root, 'src/styles.css'), 'utf8'))
console.log('built ui/dist/index.js and ui/dist/index.css')
