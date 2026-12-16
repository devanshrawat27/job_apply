/**
 * Search X for fresh posts and return them as structured data.
 *
 *   SCRIPT_ARG_QUERY   a full X search query (already includes filters)
 *   SCRIPT_ARG_COUNT   max posts to return (default 25)
 *   SCRIPT_ARG_TAB     "live" (default) or "top"
 *
 * Uses the Latest tab so we only see fresh posts. Returns OK with an empty
 * list when the query genuinely has no matches - that is not an error.
 */

import { launchBrowser, isLoggedOut } from '../utils/browser.js'
import { randomWait } from '../utils/humanize.js'
import { reportOk, reportFail } from '../utils/report.js'
import { parseArticles, waitForArticles } from '../utils/xExtract.js'

const HARD_DEADLINE_MS = 80000
const watchdog = setTimeout(() => {
  reportFail('TIMEOUT', `search exceeded ${HARD_DEADLINE_MS / 1000}s`)
  process.exit(1)
}, HARD_DEADLINE_MS)

const QUERY = (process.env.SCRIPT_ARG_QUERY || '').trim()
const COUNT = Math.max(1, Math.min(parseInt(process.env.SCRIPT_ARG_COUNT || '25', 10) || 25, 100))
const TAB = process.env.SCRIPT_ARG_TAB === 'top' ? 'top' : 'live'

function searchUrl(query, tab) {
  const param = tab === 'top' ? '' : '&f=live'
  return `https://x.com/search?q=${encodeURIComponent(query)}&src=typed_query${param}`
}

async function run() {
  const { browser, page } = await launchBrowser()

  try {
    const url = searchUrl(QUERY, TAB)
    console.log(`searching ${TAB}: ${QUERY.slice(0, 120)}`)
    await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30000 })
    await randomWait(1500, 2500)

    if (await isLoggedOut(page)) {
      reportFail('SESSION_EXPIRED', 'X is showing a login page - the session cookies are invalid')
      return
    }

    const body = await page.locator('body').innerText().catch(() => '')
    if (/performing security verification|just a moment\.\.\./i.test(body)) {
      reportFail(
        'BOT_CHECK',
        'X is showing a Cloudflare verification page - open X once and complete it',
      )
      return
    }
    if (/rate limit|something went wrong\. try reloading/i.test(body)) {
      reportFail('RATE_LIMITED', 'X is rate-limiting this search')
      return
    }

    const found = await waitForArticles(page)
    if (!found) {
      reportOk({ query: QUERY, tab: TAB, count: 0, posts: [] })
      return
    }

    const seen = new Map()

    for (let round = 0; round < 3 && seen.size < COUNT; round++) {
      const batch = await parseArticles(page)
      for (const post of batch) {
        if (seen.has(post.post_id)) continue
        if (post.is_reply || post.is_promoted) continue
        if (!post.author_handle) continue
        seen.set(post.post_id, post)
        if (seen.size >= COUNT) break
      }
      if (seen.size >= COUNT) break
      await page.evaluate(() => window.scrollBy(0, 1600)).catch(() => {})
      await randomWait(1200, 2200)
    }

    const posts = [...seen.values()]
    console.log(`found ${posts.length} unique posts`)
    reportOk({ query: QUERY, tab: TAB, count: posts.length, posts })
  } catch (err) {
    reportFail(err.code || 'ERROR', err.message)
    process.exitCode = 1
  } finally {
    await browser?.close().catch(() => {})
    clearTimeout(watchdog)
  }
}

if (!QUERY) {
  reportFail('VALIDATION', 'SCRIPT_ARG_QUERY is required')
  process.exitCode = 1
  clearTimeout(watchdog)
} else {
  run().finally(() => clearTimeout(watchdog))
}
