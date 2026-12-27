// Where the test finds React, jsdom and the rest: the node_modules of a Hermes Agent checkout.
// Override with HERMES_AGENT_DIR=/path/to/hermes-agent.
import { createRequire } from 'node:module'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const dir = process.env.HERMES_AGENT_DIR || path.join(os.homedir(), '.hermes', 'hermes-agent')
// newer checkouts keep the page's packages with the desktop app
const modules = [path.join(dir, 'node_modules'), path.join(dir, 'apps', 'desktop', 'node_modules')]
  .find(d => fs.existsSync(path.join(d, 'jsdom'))) || path.join(dir, 'node_modules')
export const NM = pathToFileURL(modules + path.sep).href
export const require = createRequire(modules + path.sep)
