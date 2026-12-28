# Site monitor

Watches websites and pings you on Discord when something changes. Runs for free on GitHub Actions, no computer of your own needed. Five kinds of watcher:

| type | what it does |
|---|---|
| `sitemap` | Tracks `lastmod` in sitemaps. Follows sitemap indexes into the child sitemaps and tells you **which URLs** are new or changed. Optionally shows **what changed on those pages**. |
| `wordpress` | Polls a WP REST endpoint (`/wp-json/wp/v2/posts`, `/media`, custom post types…). Reports new IDs and changed `modified` dates. Optionally shows **what changed in the text**. |
| `rss` | Reports new feed items (title, summary, link), oldest first. |
| `page` | Watches a whole page or one part of it (CSS selector). |
| `json` | Reads any web address that answers with **JSON** (the data behind apps and sites that only show an empty page without JavaScript) and reports new items and changed values. |
| `pdf` | Watches a PDF file and shows **which sentences changed**, even if the layout was re-flowed. |

Everything is configured in **`config.yaml`**. The first run of a new watcher only records a baseline, so you won't get flooded.

Ready-to-paste examples of every option are in **`config-examples.yaml`**.

---

## Setup (about 10 minutes)

**1. Make a Discord webhook.** In your Discord server: channel ⚙️ → Integrations → Webhooks → New Webhook → *Copy Webhook URL*.

**2. Create a GitHub repository** and upload everything in this folder. Keep the `.github/workflows/monitor.yml` path intact. The `.github` folder is hidden on a Mac: press **Cmd + Shift + .** in Finder to show it, or create the file in GitHub with *Add file → Create new file* and type `.github/workflows/monitor.yml` as the name.
- **Public repo:** Actions are free and unlimited. Your watch list and the saved snapshots in `state/` are then visible to anyone. The webhook URL stays secret.
- **Private repo:** free, but capped at 2,000 minutes/month on the Free plan. The default 15-minute schedule would exceed that. In `monitor.yml`, change `*/15` to `*/30` or slower.

**3. Add the webhook as a secret.** Repo → Settings → Secrets and variables → Actions → *New repository secret*. Name: `DISCORD_WEBHOOK_URL`, value: the URL from step 1.

**4. Run it.** Actions tab → "Site monitor" → *Run workflow*. After that it runs by itself every ~15 minutes (GitHub may delay runs by a few minutes).

---

## Adding a new website

You never take a snapshot by hand. The first run of any new watcher records the current state as the starting point, silently. From then on, changes are reported.

1. **Pick the best source.** In this order: an RSS feed (try `/feed`, `/rss`, or look for the RSS icon), then a WordPress API (add `/wp-json/wp/v2/posts` to the domain and see if it loads), then a sitemap (`/sitemap.xml`, `/sitemap_index.xml`, `/wp-sitemap.xml`), and a normal `page` watcher as the last resort.
2. **Copy a block** of the same type in `config.yaml` (or from `config-examples.yaml`), and change `name`, `url` and any options.
3. **Commit the change.** Saving `config.yaml` starts a run automatically. The new watcher records its baseline.
4. **Check the run once.** Actions tab → open the latest run → the log should say `baseline recorded` for the new watcher. A line starting with `✗` means something is wrong, such as a 403 or a wrong URL.

To start over for one watcher, delete its file in `state/` (for example `state/malta-media.json`). Its next run is a silent baseline again.

Optional, on your own computer: `python monitor.py test "Watcher name"` shows what a watcher currently sees (and which items your keywords would catch) before you commit it.

---

## Pausing and resuming

Edit `config.yaml` on GitHub (the mobile app works too), change `enabled: true` ↔ `enabled: false` for a watcher, and commit. To pause everything: Actions tab → Site monitor → **⋯** → *Disable workflow*.

A paused watcher keeps its state, so when you resume, you hear about everything that changed in between. Delete its file in `state/` to skip that.

**The channel is told.** When you add, pause, switch back on or remove a watcher in `config.yaml`, the monitor posts one short
message in Discord (under "Monitor status"), for example `🆕 Now tracking: 🇧🇪 vrt.be`, `⏸️ Tracking paused: …` or
`🗑️ Tracking stopped: …`. Paused and removed sources say that it was a deliberate change in `config.yaml`, not an error.
Several changes at once are grouped in one message. A watcher that only gets a new `name` (same address) is not announced.
The first run after installing this only records the current list, without messages. To switch the messages off, put
`announce_changes: false` under `defaults:`. The list is kept in `state/_watchers.json`.

---

## Page watchers: `mode: text` or `mode: links`?

Ask yourself: **is this page a list that grows, or a page that someone edits?**

| | `mode: text` (default) | `mode: links` |
|---|---|---|
| Question it answers | "Did the words on this page change?" | "Did new links appear on this page?" |
| You get | The changed lines, as a diff (`-` removed, `+` added) | A list of the new links, with their titles |
| Use it for | A page that gets edited: a casting page, rules, an "about" page, a status page | A list that grows: a news homepage, an archive, search results |
| Why | The page is mostly the same text with small edits | Lists change constantly. Text mode would fire whenever anything moves. Links mode ignores that and only reports links it hasn't seen before |

From the sites already in the config: the San Marino casting page is `text`, and the `rtl.lu` pages are `links`.

**Links mode and changed titles:** by default `links` only looks at URLs, so if an existing link gets a new title
(a live blog that keeps its URL), you won't hear about it. Add `notify_title_changes: true` and you also get
`✏️ old title → new title`. A change that consists only of numbers ("Comments (12)" → "Comments (13)",
"28 minutes ago" → "38 minutes ago") is ignored, because those change constantly. If you do want
those (a score in a headline, say), add `title_numbers: true`. Links that have no text are ignored, and
`keywords` also apply (the old or the new title must match). When a long title starts the same before and after,
the message is cut around the first difference, so you can see what changed.

**Changed text in a diff.** When one line was edited (a long paragraph where one word changed), the message does not show the
whole old and new line. It shows a short `-` / `+` pair for each changed spot: a few words of context and the changed words in
[brackets], with `…` where the line continues. A word that was only added or removed shows as `[]` on the other side. A line
that was rewritten almost completely, and lines that were added or removed, are shown in full.

```diff
-…Eni Vasili, [Frejtoresha] e Festivalit, Enola Bejko,…
+…Eni Vasili, [Drejtoresha] e Festivalit, Enola Bejko,…
```

If the link text contains a time that also changes its words ("28 minutes ago" → "2 hours ago"), cut it out
with `strip_patterns` (a list of regexes that are removed from every link text before anything is compared or
shown). Dutch example:
`strip_patterns: ['\d+\s+(?:seconden?|minuut|minuten|uur|uren|dag(?:en)?|we(?:ek|ken)|maand(?:en)?)\s+geleden']`.
Use single quotes, because of the backslashes.

**Tables in `mode: text` (`table_rows: true`):** by default every table cell is its own line, so when a casting
list moves "Name" from 11:00 to 11:30 you only see `-Name` and `+Name`, without the times. With `table_rows: true`
each row stays on one line (`11:00 | Name`), so the diff shows the time too. Turning it on for an existing watcher
gives one "page changed" message, because the stored text has a different format.

**`mode: matches` (for pages that hide their items):** some pages only contain a list of IDs in the source, even
inside HTML comments (`<!--<box box-left 51895483 file>-->`), and load each item from its own URL. Give a regex with
one `(...)` group around the ID (`pattern:`) and the URL of one item with `{id}` in it (`item_url:`). New IDs are
reported with the item's title and first link, and `keywords` are checked against the item's text. The first run
is a silent baseline. If an item can't be opened (error), it's retried on the next run; a 404 is skipped for good.

`mode: matches` reads the raw page source, so it also works when the items are only data inside a `<script>`
(the page builds the visible list with JavaScript). Use named groups in the pattern: `(?P<title>...)`,
`(?P<url>...)` and optionally `(?P<id>...)`. Escapes like `ę` and `\/` are decoded for you.

Not sure? Run `python monitor.py test "Name"` and look at what comes out.

---

## Keywords (only report what you care about)

Add `keywords:` to a watcher and it only reports items that match.

```yaml
- name: Dutch news
  type: rss
  url: https://example.nl/rss
  keywords: ["songfestival", "eurovisie"]
```

**Endings are handled for you.** A keyword matches any word that *starts* with it, so one entry covers all the grammatical endings:

| you write | it catches |
|---|---|
| `eurovizij` | Eurovizija, Eurovizijos, Eurovizijoje, Euroviziją… |
| `songfestival` | Songfestival, Songfestivalfinale, Songfestivals… |

Case and accents are ignored (`eirovizij` matches `EIROVĪZIJA`). Different *spellings* of a word still need their own entry, for example `eurovizij` and `eirovizij`.

**Several words that must ALL be there:** join them with `+`. `"festival+kenges"` matches a title that has a word
starting with `festival` **and** a word starting with `kenges`, in any order, with anything in between
("Festivali i 65-të i Këngës", "Festivalin e Këngës 65"). Each part follows the normal rules, so `"=esc+2026"` needs
the exact word ESC and a word starting with 2026. A list means "any of these": `["=fest", "festival+kenges"]`
matches `Fest 65` or any festival-and-kenges title. A fixed phrase with spaces (`"festivali i kenges"`) also works.

Two special forms:
- `=esc` matches only the exact word, so `ESC` but not `escalator`. Use it for short abbreviations.
- `*songfestival` also matches inside a word, such as `Eurosongfestival`.

Check a keyword before you use it: `python monitor.py match "eurovizij" "Lietuva Eurovizijoje"`.

What the keywords look at:
- **RSS:** title, summary, full content and categories of each new item.
- **Page, `mode: links`:** link text and the link's URL.
- **Page, `mode: text`:** only changed lines containing a keyword count.
- **WordPress:** title, URL and (with `diff: true`) the text.
- **Sitemap:** the page URL (so only useful when the slug contains the word).

Items that don't match are still remembered as seen, so adding keywords later never causes old items to be sent.

---

## Seeing what changed on a page

**WordPress watchers: `diff: true`.** The monitor asks the API for the content as well, and the message shows the changed lines under each modified item, or the beginning of the text for a new one. If an item's `modified` date changed but the visible text didn't, it says so. This works for posts, pages and most custom post types. Media items have no `content`, so for those the diff only works if you set `diff_fields: ["description", "caption"]`. The first change after switching it on may say "no earlier snapshot", and from the next change on you get proper diffs.

**WordPress: too many "modified" messages.** Sites often save an item again without changing its text (a plugin, a scheduled
update, a view counter). Two options:

- `only_text_changes: true`: a modified item is only announced when its text really changed (this turns on the text
  comparison by itself, so `diff: true` is not needed). The new date is still stored. An item the monitor has no earlier text
  for is announced once ("no earlier snapshot"), after that it is compared properly. New items are announced as always.
- `report_modified: false`: modified items are never announced, only new ones.

If a watcher says "modified" and the text looks the same, the change may be in something that is not compared: add the title
or summary with `diff_fields: ["title", "content", "excerpt"]`, or raise `snapshot_max_text` (default 6000 characters;
changes after that point in a long article are not seen).

**Sitemap watchers: `snapshots: true`.** When the sitemap says a URL is new or changed, the monitor opens that page and compares its text with the saved version. Notes:
- On the first run it silently saves the 30 most recently updated pages as the starting point (`snapshot_limit`). After that, every new or changed page is saved when it's seen.
- A changed page without an earlier snapshot shows "no earlier snapshot, saved now". New pages show the start of their text.
- By default it ignores `header`, `footer`, `nav` and `aside`, so a changing sidebar doesn't count. Use `snapshot_selector: "article"` (or `main`) to focus on the real content.
- Only the first ~5,000 characters of a page are compared.
- It fetches at most 15 pages per run (`snapshot_max_fetch`) to stay polite. With `snapshot_urls: ["/news/"]` you can limit which URLs are snapshotted.
- You get one message per child sitemap, so the diffs have room.

---

## JSON data (`type: json`)

Some sites (apps built with JavaScript) show an empty page to the monitor, but load their content from a JSON address. You find
it in Chrome: open the page, press F12 → **Network** → **Fetch/XHR**, reload, and look for a response that contains the list of
articles or videos. Use that address as `url`. If the address only works with certain headers, put them under `headers:`
(the monitor sends them like a browser would; the header test notebook can find out which ones are really needed).

```yaml
  - name: Romania - TVR Plus Eurovision
    label: 🇷🇴 tvrplus.ro - Eurovision
    type: json
    url: https://api.dejacast.com/api/v2/pages/eurovision
    headers:
      x-app-version: '1.3.1'
      x-device-language: ro
      x-device-os: web
      x-platform-slug: tvrplus
      x-profile-id: '401076'
    user_agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36
    items: layout.widgets[*].items[*]
    id: [show_id, link]
    title: [name, link]
    group: ^title
    summary: description
    watch: [resume_from.title]
    link_fallback: https://tvrplus.ro/eurovision
```

- `items` (required): where the list is. `layout.widgets[*].items[*]` means: in `layout`, in every element of `widgets`, in every
  element of `items`. Check it with `python monitor.py test "<name>"`: it prints every item it finds.
- `id`: which field identifies an item (the first one that has a value is used; default `id`, `uuid`, `slug`, `link`, `url`).
  An item whose id was not seen before is reported as new.
- `title`: field(s) shown as the headline (default `name`, `title`, `headline`, `link`).
- `link`: the address of an item. Default: the item's own `link`/`url` field. Or a template: `https://example.com/video/{slug}`.
  An item that doesn't have all the fields of the template (a banner without `slug`) uses its own `link`/`url` instead.
  `link_fallback`: used when an item has no address of its own (default: the `url` of the watcher).
- `image` and `image_base`, with `thumbnails: true`: a picture for each new item. `image` is the field with the picture
  (several can be listed, the first that has a value is used, e.g. `[poster_art_image, landscape_banner]`). Pictures that
  are given as a path (`artwork/x/poster.jpg`) need `image_base`, the start of the address: `https://cdn.example.com/`.
  Every new item with a picture gets its own block with its picture (at most `thumbnails_max`, default 25, as no extra
  request is needed); the others stay in the list message. `python monitor.py test "<name>"` shows the picture addresses.
- `image_replace`: swaps a placeholder inside the picture value, e.g. `{'$recipe': '1888xn'}` for addresses like
  `ichef.bbci.co.uk/images/ic/$recipe/p0pr2z55.jpg`. A picture without `https://` can get it with `image_base: https://`.
- Items without a name are shown as their address (clickable as it is).
- `group`: a label shown next to the item. A field name starting with `^` means a field of the object around the item:
  `^title` is the title of the widget the item sits in (`^^` goes one level further out). Works in `id`, `title`, `link` too.
- `summary`: field shown under a new item (default `description`; `summary: ""` for none).
- `watch`: fields whose change on an existing item is reported (`old → new`), for example the latest episode of a series.
- `report_removed: true`: also report items that disappeared. `keywords`, `dedupe`, `translate` work as everywhere else.
- A leftover state file of an earlier watcher type under the same name is ignored: the first run records a baseline.
- If the list can't be found (the address answers with an error, or the headers or a token are refused), the watcher
  fails with the reason instead of quietly seeing nothing. The first run only records what is there.
- No login tokens in `config.yaml` when the repository is public. If an address works without the `authorization` header
  (try it), leave it out.

## PDF files

```yaml
- name: Armenia terms and conditions
  type: pdf
  url: https://eurovision.am/media/landing/TermsAndConditions_en.pdf
```

Every run, the monitor downloads the file and reads its text. If the text changed, you get the changed **sentences** (`-` removed, `+` added), plus the file size and page count. The comparison is done per sentence, so a paragraph that is only re-wrapped, or moves to another page, doesn't count as a change. Page numbers and headers or footers that repeat on the pages are ignored automatically.

- **File replaced, same text:** you get "PDF file changed (text identical)". This happens when someone re-exports the file. Add `text_only: true` to ignore such changes. With `keywords:` set, they're ignored automatically.
- **Scanned PDFs** (a photo of a page) have no text to read. You can only be told that the file changed. `python monitor.py test "Name"` shows how much readable text the monitor finds, and the log says so on the first run.
- **Lines that always change** (like "Printed on …") can be skipped with `ignore_patterns: ['^Printed on']`. Matching sentences are left out of the comparison.
- **New filename** (like `..._2026.pdf`): a watcher on the old URL won't notice. Watch the page that links to the PDFs with a `page` watcher in `mode: links` instead.
- Other options: `max_size_mb` (default 25), `max_pages` (default 300), `snapshot_max_text` (how much text is stored, default 60,000 characters), `keywords`.
- This needs the `pypdf` library, which is in `requirements.txt`. If you update `monitor.py`, update `requirements.txt` too.

---

## Pages and files that come and go (404)

Some URLs answer "404 not found" until something is published, and sometimes disappear again. Normally a 404 counts as an error: you'd get a "check failed" alert, and when the file finally appears it would be recorded silently as the starting point. For these URLs, add `allow_missing: true`:

```yaml
- name: Armenia terms (no language suffix)
  type: pdf
  url: https://eurovision.am/media/landing/TermsAndConditions.pdf
  enabled: true
  allow_missing: true
```

Then a 404 (or 410) is a normal state, and you get:
- **🟢 Now online** when the page or file appears, with its size and the start of its text.
- **🔴 No longer online** when it disappears again. Add `notify_removed: false` if you don't want those.
- **🟢 Online again** when it comes back. It says whether the content is the same as the last version it saw, and if not, the usual diff follows in a second message.
- Nothing while it stays missing.

It works for `pdf` and `page` watchers. Only a real 404/410 counts as "missing". Other errors (403, 500, timeouts) are still reported as failures. If a site shows a "not found" page with a normal 200 status instead of a real 404, the monitor can't tell it's missing. Also keep in mind that the monitor checks every ~15 minutes, so a file that is only online for a few minutes can be missed.

---

## Display names (`label`)

The name above each Discord message is the watcher's `name`. To show something different, add `label:`:

```yaml
- name: Romania sitemap
  label: 🇷🇴 Romania · sitemap
```

Keep `name` unchanged, since it decides the file in `state/`. If you do rename a watcher, rename its state file to match (the name in lowercase with dashes) or accept one silent re-baseline.

---

## Choosing a part of a page (selector)

**Bookmarklet (hover-to-pick, like the Chrome extension).** Create a new bookmark in your browser, name it "Pick selector", and paste the entire contents of `bookmarklet.txt` as its URL. On any page, click it, hover until the element you want is highlighted, click, and the CSS selector is copied to your clipboard. Paste it as `selector:` in `config.yaml`.

**Or DevTools:** right-click the element → Inspect → right-click the highlighted node → Copy → Copy selector.

Useful page options: `exclude_selectors: ["footer", ".cookie-banner"]` removes noisy parts, and `ignore_patterns: ["^Updated \\d+"]` ignores lines matching a regex. If `test` shows an empty page, the content is loaded by JavaScript, which a plain fetch can't see.

Other commands: `python monitor.py list`, `python monitor.py run --dry-run` (print what would be sent, send nothing).

---

## Pictures in messages (`thumbnails: true`)

Add `thumbnails: true` to a watcher and the message gets a small picture at the top right (click it in Discord to
enlarge to the full picture). The picture in the message itself is always small, whatever the file size: Discord decides that. It works for WordPress, RSS, sitemap and `mode: links` watchers, and it is always the picture that belongs to the article, never
a generic image. If no picture can be found, the message is sent without one. `thumbnails_max: 5` is the most article pages
a watcher opens per run to look for pictures. You can switch it on for everything with `thumbnails: true` under
`defaults:`, and off for one watcher with `thumbnails: false`.

The log says where each RSS picture came from, or why there is none (`picture from feed: …`, `picture from article page
(og:image): …`, `picture: none - …`, `no picture lookup for …: limit of 5 page loads reached`). A line
`sent to Discord (1 message(s), 0.8s)` follows each delivery, and `Discord rate limit: waiting …` appears when Discord
makes the monitor wait.

**RSS:** each item gets its own picture, taken from the feed (the media tags and image attachments that many feeds carry, or
the first real picture in the item's text). When a feed offers several sizes, the widest one is used. If the feed has none for that item, the monitor opens the article and uses
its `og:image`, the picture the site itself shows when the article is shared. Not every site has one.

**Sitemap:** a sitemap only lists addresses, so for each new page (the first `thumbnails_max` per run) the monitor opens
the page and reads its title, picture and description. A page with a picture gets its own message with that title,
picture and description (and the translation, if `translate` is on). Pages without a picture, and all the rest, stay in
the usual list message.

**Page watchers with `mode: links`:** for each new link (the first `thumbnails_max` per run) the monitor opens the article
and reads its title, picture and description. A link whose page has a picture gets its own message, with the link text as
title, the picture, the description and the translation (if `translate` is on). Links without a picture stay in the usual
"N new link(s)" list message. This also works with `thumbnails: upload`.

**WordPress:** every new item that has a picture gets its own block in the message, with its title (linked) and its own
thumbnail, so three new pictures give three thumbnails. At most `thumbnails_max` items per run (default 25 for media,
where the pictures are already in the list and cost no extra request; default 5 for posts and pages, which need one extra
request per picture); the rest, and items without a picture, stay in the usual list message. Discord shows at most 10 blocks
per message, so more are sent as several messages in a row.

- **Media watcher** (`/wp-json/wp/v2/media`): the block links to the file itself (not to the item's own page, which many
  sites switch off) and shows the file name when the item has no title. The picture is in its full original size. Only a
  file over 8 MB gets a smaller version (large, then medium), because Discord stops showing pictures above about 10 MB.
  PDFs, video and SVG get no picture and stay in the list message.
- **Posts and pages**: the featured image of each new item that has one (one extra small request per item, at most
  `thumbnails_max` per run).
- The "🔢 total items" line is left out when the pictures already explain the change.

**Sites whose pictures Discord can't load (`thumbnails: upload`):** some sites block Discord's picture loader, so
the message shows no picture even though the address is right. With `thumbnails: upload` the monitor downloads the picture
itself and attaches it to the Discord message, so Discord no longer has to fetch it from the site. Everything else works the
same (small picture in the message, click to enlarge).

- Nothing is stored in the repository or in `state/`: the picture lives only in the Discord message.
- Pictures over 5 MB are not uploaded (change it with `upload_max_mb: 8` on the watcher); the message then falls back to the
  normal picture link.
- If the download fails (the site blocks this server too, or it is not a jpg/png/gif/webp), the message falls back to the
  normal picture link and the log shows one line saying so. Other pictures from a host that blocks us are not tried again during that run.
- Uploading adds one small download per picture and only happens for messages that are really sent.
- Can also be used under `defaults:`, but it is best kept for the sites that need it.

---

## Translating headlines (`translate`)

Add `translate: en` under `defaults:` in `config.yaml` and every new headline gets an English line below it:

```
🆕 [Водещата на „Евровизия“ …](link)
🌐 *The host of "Eurovision" …*
```

For RSS items the translation is shown in bold at the top, followed by an empty line and the original summary.

- It applies to new links (`mode: links` and `matches`), RSS items and WordPress posts. Text diffs and PDFs are not translated, and neither are bare sitemap URLs (sitemap pages that get their own picture message are).
- Switch it off for one watcher with `translate: false` (do this for sites that are already in English: they would only cost characters). Another language: `translate: de`.
- It uses Google Cloud Translation (Basic). Put the API key in the repo secret `GOOGLE_TRANSLATE_API_KEY` (and add the env line to the workflow, see `.github/workflows/monitor.yml`).
- Only headlines of items that are about to be reported are translated, and every translation is remembered in `state/_translations.json`, so the same headline is never paid for twice. A headline that is already in the target language gets no extra line.
- Failure is harmless: no key, a quota error or an outage just means messages without the translation line. After a key/quota error, no more requests are made during that run.
- Test the setup: `GOOGLE_TRANSLATE_API_KEY=... python monitor.py translate "Нова песен"`.

---

## The same article from two sources (`dedupe`)

If you follow a site through both its RSS feed and a page (or WordPress, or a sitemap), a new article would normally be
announced twice. Give those watchers the same `dedupe:` name and it is announced once, by whichever watcher sees it first.
The other one stays silent, and still catches it if the first one misses it.

```yaml
  - name: Belgium RSS
    type: rss
    url: https://example.be/rss
    dedupe: belgium
  - name: Belgium news page
    type: page
    mode: links
    url: https://example.be/nieuws
    dedupe: belgium
```

- Articles count as the same when the address matches (`http`/`https`, `www.`, a trailing `/` and tracking parameters like
  `utm_source` are ignored) or when the headline is the same (letters, accents and case are ignored; headlines shorter than
  15 characters are too general to compare). Only the first 60 characters of a headline count, so a headline one source cuts
  short still matches.
- The same article on another sub-domain of the same site counts as the same too: `festivali.rtsh.al/<article>` and
  `rtsh.al/<article>` are one article. This only applies to long article addresses (last part of the address at least 20
  characters) on the same main domain, so short pages like `/news` are never mixed up, and different sites never match
  on their address.
- **Sites that change the address when they change the headline** (`…/izmama-s-bileti-…-1428276news.html` becomes
  `…/izamam-s-bileti-…-1428276news.html`): add `dedupe_id`, a pattern that picks the article number out of the address.
  Only that number is compared, so a changed headline or a fixed typo in the address no longer counts as a new article.
  The watcher needs a `dedupe:` name too. If the pattern has brackets, what is inside the first brackets is used,
  otherwise the whole match. It can also be set under `defaults:`.

  ```yaml
      dedupe: bnt
      dedupe_id: '(\d+)news\.html'
  ```
- **WordPress media items** are only compared by the address of their file, never by their title: a picture often has the
  same title as the post it belongs to, and must not make that post look like a duplicate.
- **Nothing disappears silently.** The log says for every skipped duplicate why it was skipped (same address, same headline,
  same article number…), and the last line of the run lists them all with the watcher's name:
  ```
  1 duplicate item(s) not announced again:
    - Greece - WP Posts: Η πρώτη συμμετοχή… (same headline)
  ```
- It only applies to new items (new feed entries, new links, new posts, new sitemap URLs), not to changed pages or text diffs.
- Use one name per group, and give **all** watchers that can see the same article that name (for example both `rtsh.al` watchers).
  Different groups never affect each other. `dedupe: true` puts a watcher in the group `default`;
  under `defaults:` it applies to every watcher.
- It is remembered in `state/_announced.json` for 60 days. The log says how many duplicates were skipped.

---

## Name and picture of the bot (`bot_name`, `bot_avatar`)

Under `defaults:` in `config.yaml`:

```yaml
defaults:
  bot_name: Tall Top Tipster
  bot_avatar: https://i.ibb.co/YTXt6c1x/mg.png     # a direct link to the image file
```

Without these lines the built-in values are used (the same name and picture), so a new `monitor.py` never resets them.

---

## Good to know

- **Feeds with one item per page.** Some WordPress feeds only show the latest post (`?paged=2` shows the one before). Add `pages: 3` to an RSS watcher and each run reads the first 3 pages. A page that fails or is empty just stops the loop.
- **Some sites block GitHub's servers.** Sites behind Cloudflare or similar protection sometimes answer data-center traffic with 403. You'll get a Discord alert after 3 failed runs in a row (`fail_alert_after`) and another when it recovers. A site that blocks it consistently can't be monitored this way.
- **Failure alerts are short and grouped.** The cause is shown in one line ("⏱️ Timed out (no answer within 30 s)", "🚫 HTTP 403: access denied", "🌐 Site not found (DNS error)"), and when several watchers of the same site fail with the same cause in the same run you get ONE message listing them (and one "working again" message). The full technical error is in the Actions log. For a flaky site, raise the threshold on that watcher: `fail_alert_after: 8` (about an hour at a 7-minute rhythm).
- **A site that can't be reached at all** (DNS error, connection refused, SSL problem, no connection within the timeout) is tried once per run: the other watchers on the same site are skipped for that run without counting as failures, so the run stays fast.
- **A site that hangs can't block the run.** Every check has a time limit of 120 seconds (`watcher_timeout`, under `defaults:` or per watcher; `0` = no limit). A check that goes over it is stopped and counts as a failed check for that run (shown as "⏱️ Stopped after 120 s"), and the other checks on the same site are skipped for the rest of the run. A site's `Retry-After` header ("come back in 3 hours") is ignored: after two quick retries the check simply fails and tries again next run.
- **Sitemap `lastmod` quirks.** Some sites bump every `lastmod` on every request or leave it out. Then you'll see constant "changes" (try `ignore_urls`) or none.
- **Big sitemap indexes.** `max_children: 80` per watcher by default. Use `include_children` / `exclude_children` (regexes) to focus.
- **Links with a space in them** (`/Bogdan Nigai/ro`) are converted to `%20` before they go to Discord, the way a browser does. Discord refuses a whole message that contains one.
- **A message Discord keeps refusing.** If Discord answers 400, the log shows what was sent and why, the messages are sent one by one, and the one that is refused is tried again without its picture. If it is still refused it is skipped (so it can't block everything behind it), and you get a Discord message "⚠️ N message(s) could not be delivered" with its title, link and Discord's reason, so you know something is missing.
- **Discord outage?** If a message can't be delivered, the change isn't marked as seen, so it's reported on the next run.
- **Idle repos.** GitHub pauses scheduled workflows in public repos after 60 days without repository activity. The monitor commits a small heartbeat file weekly to avoid that. If GitHub does disable it, one click on "Enable workflow" in the Actions tab brings it back.
- **State size.** Snapshots live in `state/` in your repo. They're capped (about 100 pages per sitemap watcher, 50 texts per WordPress watcher).
- Be polite: intervals in minutes, not seconds.

---

## Updating an existing install

Replace `monitor.py`, `requirements.txt` (and this README) in your repo: *Add file → Upload files*, drop the new files with the same names, and commit. Do **not** replace your `config.yaml`; copy what you need from `config-examples.yaml`. Existing state files keep working. The next scheduled run uses the new code.
