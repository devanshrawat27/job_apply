/**
 * Scroll the logged-in home feed and return fresh posts as structured data.
 *
 * The search queries only see posts that match the keywords. The home feed adds
 * people/companies the account already follows - often founders who post a
 * role directly.
 *
 *   SCRIPT_ARG_COUNT    max posts to return (default 40)
 *   SCRIPT_ARG_SCROLLS  how many feed pages to scroll (default 8)
 */

import { launchBrowser, isLoggedOut } from '../utils/browser.js'
import { randomWait } from '../utils/humanize.js'
import { reportOk, reportFail } from '../utils/report.js'
import { parseArticles, waitForArticles } from '../utils/xExtract.js'

const HARD_DEADLINE_MS = 90000
const watchdog = setTimeout(() => {
  reportFail('TIMEOUT', `feed scan exceeded ${HARD_DEADLINE_MS / 1000}s`)
  process.exit(1)
}, HARD_DEADLINE_MS)

const COUNT = Math.max(1, Math.min(parseInt(process.env.SCRIPT_ARG_COUNT || '40', 10) || 40, 120))
const SCROLLS = Math.max(1, Math.min(parseInt(process.env.SCRIPT_ARG_SCROLLS || '8', 10) || 8, 20))

async function run() {
  const { browser, page } = await launchBrowser()

  try {
    console.log('scrolling home feed')
    await page.goto('https://x.com/home', { waitUntil: 'domcontentloaded', timeout: 30000 })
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
      reportFail('RATE_LIMITED', 'X is rate-limiting the home feed')
      return
    }

    const found = await waitForArticles(page, 20000)
    if (!found) {
      reportOk({ count: 0, scrolls: 0, posts: [] })
      return
    }

    const seen = new Map()
    let rounds = 0

    for (; rounds < SCROLLS && seen.size < COUNT; rounds++) {
      const batch = await parseArticles(page)
      for (const post of batch) {
        if (seen.has(post.post_id)) continue
        if (post.is_reply || post.is_promoted) continue
        if (!post.author_handle) continue
        seen.set(post.post_id, post)
        if (seen.size >= COUNT) break
      }
      if (seen.size >= COUNT) break
      await page.evaluate(() => window.scrollBy(0, 1800)).catch(() => {})
      await randomWait(1200, 2000)
    }

    const posts = [...seen.values()]
    console.log(`feed: ${posts.length} unique posts after ${rounds} scrolls`)
    reportOk({ count: posts.length, scrolls: rounds, posts })
  } catch (err) {
    reportFail(err.code || 'ERROR', err.message)
    process.exitCode = 1
  } finally {
    await browser?.close().catch(() => {})
    clearTimeout(watchdog)
  }
}

run().finally(() => clearTimeout(watchdog))
