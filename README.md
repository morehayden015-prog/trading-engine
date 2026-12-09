# Job Hunter

Runs on Railway next to the trading bot. Every few hours it:

1. Reads the job pages in `sources.json` (Patterson-UTI, entry-level oilfield jobs in TX).
2. Uses Claude (Haiku) to pull each listing out of the page, then filters to entry-level field jobs in the target states. Patterson-UTI jobs get through from any state.
3. Opens each new match. If the posting says *email your resume to X*, it writes a short email and sends it with `resume.pdf` attached. Everything else gets pinged to Discord with the link so you can apply online.
4. Logs everything on the dashboard: found, emailed, apply-online, hiring events, and the status you set (applied / interview / offer / rejected).

## Guard rails
- `DRY_RUN=true` by default. Nothing gets emailed until you flip it to `false`.
- Max `MAX_EMAILS_PER_DAY` emails a day (default 8), and only one email per company every `COMPANY_COOLDOWN_DAYS` (default 14).
- It only emails an address that appears on the posting in an "email your resume to" sentence. It never emails accommodation, privacy or no-reply addresses.
- Claude can't invent job links. Any URL that isn't on the page gets dropped.
- It doesn't log into job portals and doesn't touch Indeed or LinkedIn accounts.

## Railway setup (same project as trading-engine)
1. **+ New → GitHub Repo** → pick the repo/branch this code lives on.
2. **Settings → Volumes:** add a volume mounted at `/app/data`.
3. **Variables:** copy everything from `.env.example`, and set `DB_PATH=/app/data/jobs.db`.
4. **Settings → Networking → Generate Domain** to get your dashboard URL.
5. Open the URL, log in with `DASHBOARD_PASSCODE`, and hit **Scan now**.

### Gmail App Password
Google Account → Security → turn on 2-Step Verification → search "App passwords" → create one named "Job Hunter" → paste the 16 characters into `SMTP_PASSWORD`.

### Discord
In your server, make a `#job-hunt` channel → Edit Channel → Integrations → Webhooks → New Webhook → Copy URL → `DISCORD_JOBS_WEBHOOK`.

## Adding job sites
Add `{"name": "...", "url": "..."}` to `sources.json` and push. Pages that block bots show up under **Recent scans → Errors**. To add a single job, paste its link into **Add** on the dashboard.

## Cost
Each scan is about 8 pages plus each *new* match on Haiku, usually a few cents per scan. To spend less, raise `SCAN_EVERY_HOURS`.
