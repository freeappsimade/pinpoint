# pinpoint

Searches the career sites of 718 companies for the jobs you choose: the 500 largest US companies (2026 list), 195 tech and security companies, 23 large private companies, and any others you add. It shows them in a web app on your own machine. It comes set up for security roles (vulnerability management, application security, GRC and related work), and every search term can be changed. Nothing is sent anywhere except the requests to the career sites.

## Run it

```
./run.sh
```

The first run creates a private Python environment in `.venv` (needs Python 3.11 or newer, from https://www.python.org/downloads/), then opens http://127.0.0.1:8765. On Windows, double-click `run.bat` instead. The welcome page asks you to check the search terms, then press **Scan tech & security first** to see results sooner, or **Scan all**. A first scan of every company can take over an hour.

If the app is already running, `./run.sh` says so and opens it instead of starting a second copy. If another program is using port 8765, the app picks the next free port and prints the address to open.

The version number is printed when the app starts and shown at the bottom of the **Search settings** tab. Please mention it when reporting a problem.

From the terminal, without the web page:

```
./run.sh scan --top 50          # the first 50 in the list, or --only "Cisco"
./run.sh report                 # what the last scan could and couldn't read, by platform, with reasons
```

## Moving up from an earlier version

1. On the **Applied** tab of the old app, click **Download a backup**. It covers every job you've applied to, saved or hidden, with your dates, answers, status and notes, and the companies you added. Backups from F500 Jobs, this app's earlier name, restore too.
2. Stop the old app (Ctrl+C in its terminal) and unzip the new one next to it. Don't unzip it over the old folder or delete the old folder yet.
3. Copy the old `data` folder into the new folder, replacing the empty one if there is one. It holds your jobs, saved and applied marks, settings and scan history. If that copy goes wrong, start the new app and use **Restore from a backup** on the Applied tab with the file from step 1.
4. If you had edited `config/keywords.json` or `config/settings.json`, copy those into the new `config` folder too. An edited `keywords.json` is read once, on first start. After that, everything is changed on the **Search settings** tab.
5. Run `./run.sh`.

If you get the app with git, stop it, run `git pull`, and start it again. Your `data` folder isn't part of the repository, so it stays as it is.

The first time a new version opens your database, it saves a backup of your marks in `data/backups` before changing anything. Updates only add to the database.

The first version didn't store the postings it dropped, so run one scan before judging a filter change by its preview.

## Search settings

Everything about what gets searched and kept is on the **Search settings** tab. No files to edit.

Nothing about security is fixed in the code. To search for another kind of job, change the search terms, the types of work, the titles to throw out and, under advanced options, the broad word. **Where to look** (the USA, Canada, Europe or the whole world) and the search links on the Companies tab are set there too.

- **Search terms** are typed into every career site's own job search. A change to these needs a new scan.
- **Titles to keep** are phrases grouped into categories. Add, rename, switch off or delete categories here. Under advanced options a category can also leave out titles with certain words, which is how **Threat hunting (mid-level)** skips senior, lead, manager and junior titles. Those jobs still count as **Other security**.
- **Titles to drop** win over the ones to keep, unless one of the exceptions also matches.

Phrase changes apply as soon as you save, because postings that were dropped are remembered. Before you save, the panel on the right shows which jobs would be added, removed or moved. **Try a title** explains why any title is kept or dropped. The last 50 saves can be loaded again, and **Download a backup** gives you a file to keep.

When an update brings new types of work or search terms, they're added by themselves only if you still use the settings the app came with. If you've changed yours, a notice at the top of the page offers the new ones instead. **Add to my settings** adds them and leaves everything else as you had it. **No thanks** stops the offer.

Broad word first: many sites return their whole list for "security" within the limit, which catches titles no specific phrase would. Where that happens, terms containing the word are skipped. Where the list is too long, the specific terms are used instead.

## Day to day

- **Jobs tab.** Click a title to open the details and the description. **Save** and **Hide** are on every card, and **Collapse** at the bottom folds an open job back up. The **Show** menu picks what's listed: everything except hidden jobs (the default), everything except hidden and applied ones, or only your saved, applied or hidden jobs. To bring a hidden job back, choose **Hidden** and press **Unhide**. After any of these, **Undo** appears at the bottom for ten seconds. Marking a job as applied also folds it up.
- **New jobs.** The number beside **Jobs** counts postings you haven't seen yet, in the types of work you have ticked. A posting counts as seen once its card has been on screen for a second. Tick **Only new since you last looked** to list just those, or press **Mark all as seen**.
- **Repeated postings.** Postings with the same title, employer and work mode share one card. Open it to see each one, with its own link and **Mark as applied**. **Save** and **Hide** on the card cover all of them. Untick **Group repeated postings** to list them one by one.
- **Applied tab.** Every job you mark as applied, with the date you applied, Yes/No buttons for whether the company contacted you and whether you had an interview, and a status (In progress, Offer, Rejected, Withdrawn). **Notes and description** holds your own notes and the job description as the app saved it, which stays after the posting is taken down. After 14 days without an answer a reminder appears. **I followed up** restarts that count. **Find** searches titles, companies, offices, your notes and the saved descriptions. **Download a backup** saves all your marks to a file, and **Restore from a backup** puts them back.
- **Automatic backups.** The app also saves your marks to `data/backups` when you change something, and before every update and restore. It keeps the last 10 days with changes. Restore any of them on the Applied tab. They are on the same disk as the app, so download a backup now and then too.
- **Where to look.** Pick **USA** (the default), **Canada**, **Europe** or any mix of them. Jobs with no office in those places are left off the Jobs tab; jobs that don't say where they are stay listed. **Whole world** lists everything. The Country filter narrows it down whenever more than one country is in view. Europe is the EU, the UK, Switzerland, Norway, Iceland, Ukraine, Moldova, Serbia and North Macedonia. Scans read every posting either way, so switching takes effect at once.
- **Scan schedule.** Scans run only when you press **Scan**, unless you choose every 4, 8, 12 or 24 hours. Scheduled scans run only while the app is running and the computer is awake. Please keep it to a few scans a day: every copy of this app scanning more often is how career sites come to block it.
- **Scanning part of the list.** The menu next to **Scan** offers every company, each group (Largest US companies, Tech & security, Large private companies, and any groups you add) and your scan lists.
- **Scan lists.** Group companies you care about, then pick the list in the menu next to **Scan**.
- **One company's jobs.** On the Companies tab, click a company's name to see only its jobs. Press **×** beside the job count to see every company again.
- **Leaving companies out.** On the Companies tab, untick **In scans** for companies you never want scanned. Companies you added can also be removed there.
- **Failing and unreachable companies.** The Companies tab counts each company's failed scans in a row. **Failing** lists those with 1 to 4, and **Unreachable** those with 5 or more, each with the reasons. Scans pass over unreachable companies, scheduled ones included. **Try again** (or **Try all again**) scans them now, and any that can be read go back to normal scans. **Remove from list** also puts a company back, with its count at zero. Saving a new address with **Set page** does the same. A company isn't counted as failing when the app skipped it because Workday was refusing everyone, or when your own connection was down.
- **Reset all settings** at the bottom of Search settings puts every setting back to how the app came, after asking first. Your jobs, applications and marks are kept.

## Adding companies

On **Search settings → Companies**, paste a list or choose a CSV file. Each line needs a company name and its website. A careers page and a group name are optional:

```
name,website,careers_page,group
CrowdStrike,crowdstrike.com,,Tech & security
Acme Credit Union,acmecu.org,https://www.acmecu.org/careers,My list
```

**Check the list** shows what would happen to each line before anything is added:

- **New** companies are added.
- **Already listed** ones are skipped, matched by website domain or by name without "Inc.", "Corp." and the like.
- **Repeated** lines and **problems**, such as a missing or local website, are skipped too.

Companies without a group go into "My companies". The scanner works out which hiring platform each company uses the first time it scans them.

Any AI chat can write such a list. The section has a prompt to copy: fill in the kind of companies and the place, paste the answer back, and check it. AI lists can contain mistakes. The check catches bad websites, not wrong companies.

Added companies are stored in `data/jobs.db`, so app updates never remove them, and the backup on the Applied tab includes them. The two built-in groups are always included. To skip companies you don't want, untick them on the Companies tab.

## What the dates mean

- **Date posted** is the date on the company's own posting. Some sites only say "30+ days ago", which shows as "Over 30 days ago".
- **No date given** means the site doesn't publish one. "First found" under it is when this app first saw the job. These sort below dated jobs under **Newest posting**. Sort by **Most recently found** to mix them in.
- **New** means the posting hasn't been on your screen yet. After the very first scan nothing is marked new, because everything would be.

## How it's put together

```
config/companies.json ─► scan.py ─► discover.py   which hiring platform is behind this careers page?
  718 built-in companies,  │    └─► adapters.py   one adapter per platform, 20 in all
  plus the ones you add,   │    └─► http.py       pacing, robots.txt, block detection, address checks
  each with places to look ▼
                       classify.py   category, office location, remote / hybrid / on-site
                           ▼
                       data/jobs.db (SQLite) ─► main.py ─► app/static (the page)
```

There is no per-company scraping code. Most large employers run on a handful of hiring platforms, so each company is an entry in `companies.json` that names its platform. For each company the scan:

1. Tries its sources in order, Workday always last, until one answers.
2. Tries one broad word, then whichever search terms are still needed, through that site's own job search, and keeps postings whose title matches a category. Each search reads up to 200 results (changeable under advanced options), and keeps going, up to 1,000, while it is still finding jobs no other search found.
3. Opens each new match once to read the description, every office listed, pay and work mode. Later scans skip postings already read.

An entry marked `auto` means the platform isn't known in advance. The careers page is read and fingerprinted at scan time, and the answer is kept for 30 days, unless the company then fails to scan. Where a site's own search is off limits, the public job feed it publishes for search engines is read instead, and a plain page of links to job pages is followed from page to page.

## Remote, hybrid, on-site

The work mode comes from the title, the location, the site's own field or the description. Open a job to see the exact words it was based on. Two rules worth knowing:

- If the posting says nothing, it shows **Not stated**. It is never assumed to be on-site.
- If a job is tagged remote but the text asks for office days, it counts as hybrid.

## When a site can't be read

The Companies tab shows a status for every company:

| Status | Meaning |
|---|---|
| Read | Every search was read to the end |
| Partly read | A search was still finding new jobs at 1,000 results, or it stopped partway |
| Refused | The site answered with a bot check or a 401/403 |
| Asks not to be crawled | robots.txt disallows the job search |
| Couldn't be read | Moved, empty, down, or a layout the app doesn't know |
| No readable search | Known in advance to have no search the app can use |

Everything below "Partly read" is listed under **Check by hand**, with links that open that company's own search with the term filled in.

**Workday** is the big one. Since mid-November 2026 its firewall has been giving automated clients a bot challenge, from home connections as well as servers. This app identifies itself honestly and does not try to get past challenges: no browser impersonation, no proxies, no CAPTCHA solving. After three refusals in a row it leaves Workday alone for the rest of that scan. If Workday does let it through, expect the first full scan to take an hour or more, because all Workday companies share one slow lane.

If a company moved to a new careers site, use **Set page** on its row and paste the address.

## Adjusting it

- Search terms, categories and phrases: the **Search settings** tab.
- `config/settings.json`: port, pacing and limits. It is created on first start. `companies_at_once` can go down if your connection struggles.
- `config/companies.json`: the built-in companies and each one's sources. App updates replace this file, so add your own companies on **Search settings → Companies** instead.

Your data is one file, `data/jobs.db`, which also holds your search settings. Backups of your marks are beside it in `data/backups`. Deleting it starts over, so download a backup of the settings first if you want to keep them.

## Security notes

Binds to 127.0.0.1 only. Requests with any other Host header are refused (DNS rebinding), and anything that changes state needs a custom header and same origin (CSRF). Scraped text is only ever inserted as text, under a CSP with no inline script. Outbound requests are https-only and refuse private addresses, including after redirects. CSV cells that start with a formula character are escaped.

## Tests

```
.venv/bin/python -m pip install pytest pytest-asyncio
.venv/bin/python -m pytest
```

Check each site's terms before using this for anything beyond your own job search.

## Security

To report a security problem, and for how the app keeps your data on your computer, see [SECURITY.md](SECURITY.md).

## License

MIT, see `LICENSE`. The font and the company list are covered in `THIRD_PARTY.md`.
