/**
 * Read X posts from the current frontend.
 *
 * X replaced the old `article[data-testid="tweet"]` / `time[datetime]` markup
 * with plain articles. The author, handle and timestamp now live in links and
 * a `*-time` anchor, so the scraper reads those instead of the removed test ids.
 */

export function clean(value) {
  return String(value || '')
    .replace(/\s+/g, ' ')
    .trim()
}

/** Turn "20m", "3h", "Dec 12" into an ISO timestamp. */
export function parseRelativeTime(value) {
  const now = Date.now()
  const text = clean(value).toLowerCase()
  const match = text.match(/^(\d+)\s*(s|m|h|d)$/)
  if (match) {
    const amount = parseInt(match[1], 10)
    const unit = { s: 1000, m: 60000, h: 3600000, d: 86400000 }[match[2]]
    return new Date(now - amount * unit).toISOString()
  }
  if (/now|just now/.test(text)) return new Date(now).toISOString()
  const parsed = Date.parse(`${text} ${new Date(now).getUTCFullYear()} UTC`)
  if (!Number.isNaN(parsed)) return new Date(parsed).toISOString()
  // A live search is fresh even when the timestamp text is missing.
  return new Date(now).toISOString()
}

export async function waitForArticles(page, timeoutMs = 18000) {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const count = await page
      .evaluate(
        () =>
          [...document.querySelectorAll('article')].filter((article) =>
            article.querySelector('a[href*="/status/"]'),
          ).length,
      )
      .catch(() => 0)
    if (count > 0) return true
    await page.evaluate(() => window.scrollBy(0, 600)).catch(() => {})
    await new Promise((resolve) => setTimeout(resolve, 900))
  }
  return false
}

export async function parseArticles(page) {
  const raw = await page.evaluate(() => {
    const clean = (value) => (value || '').replace(/\s+/g, ' ').trim()
    const out = []
    const seen = new Set()

    for (const article of document.querySelectorAll('article')) {
      const statusLinks = [...article.querySelectorAll('a[href*="/status/"]')]
      const timeLink =
        article.querySelector('a[id$="-time"]') ||
        statusLinks.find((link) => /\/status\/\d+$/.test(link.getAttribute('href') || ''))
      const href = timeLink?.getAttribute('href') || ''
      const match = href.match(/^\/([^/]+)\/status\/(\d+)$/)
      if (!match) continue
      const [, handle, postId] = match
      if (!handle || !postId || seen.has(postId)) continue
      seen.add(postId)

      const nameNode =
        article.querySelector('div[dir="auto"][class*="font-semibold"]') ||
        article.querySelector('div[class*="font-semibold"]')
      const textNode =
        article.querySelector('[id$="-text"]') ||
        [...article.querySelectorAll('div[dir="auto"]')].sort(
          (a, b) => clean(b.innerText).length - clean(a.innerText).length,
        )[0]
      const fullText = clean(article.innerText)
      out.push({
        post_id: postId,
        post_url: `https://x.com/i/web/status/${postId}`,
        post_content: clean(textNode?.innerText || fullText).slice(0, 800),
        author_handle: handle,
        author_name: clean(nameNode?.innerText) || '',
        time_text: clean(timeLink.innerText),
        is_reply: /Replying to/i.test(fullText),
        is_promoted: /^(promoted|ad)\b/i.test(fullText.slice(0, 40)),
      })
    }
    return out
  })

  return raw.map((item) => ({
    post_id: item.post_id,
    post_url: item.post_url,
    post_content: item.post_content,
    author_handle: item.author_handle,
    author_name: item.author_name,
    posted_at: parseRelativeTime(item.time_text),
    is_reply: item.is_reply,
    is_promoted: item.is_promoted,
  }))
}
