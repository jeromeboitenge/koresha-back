# Deploying Koresha

The API runs on **Render** (free web service, built from the `Dockerfile`), the database on
**Neon** (free PostgreSQL), and the website on **Vercel**. The website forwards `/api/v1/*` to the
API, so the browser only ever talks to the Vercel address and the login cookie keeps working in
every browser, including Safari and iPhones.

```
Browser ──► https://koreshi.vercel.app ──/api/v1/*──► https://koresha-api.onrender.com ──► Neon
```

Allow about 30 minutes. You need accounts on Neon, Render and Vercel (sign in with GitHub).

---

## 1. Create the database (Neon)

1. Go to <https://neon.tech> → **New project**. Name it `koresha`, pick the region closest to your
   users (for example *AWS Europe (Frankfurt)*), PostgreSQL 17.
2. On the project dashboard click **Connect**, keep the **default** branch and database, and copy
   the connection string. It looks like:

   ```
   postgresql://neondb_owner:xxxx@ep-xxxx.eu-central-1.aws.neon.tech/neondb?sslmode=require
   ```

   Keep it private: it contains the database password.

## 2. Create the tables and load the demo data (from your computer)

Render's free plan has no command line, so run this once from this folder:

```sh
cd backend
export DATABASE_URL='paste-the-neon-connection-string-here'
.venv/bin/alembic upgrade head      # creates the tables
.venv/bin/python -m app.seed         # loads the demo data (refuses if users already exist)
unset DATABASE_URL
```

The demo logins (password `Koresha#2026`) are `jordan.ellis@demo.koresha` (customer),
`marcus.vance@demo.koresha` (technician) and `claire.sutton@demo.koresha` (administrator).
Anyone who knows them can sign in, so use this database for demos only.

## 3. Deploy the API (Render)

1. Go to <https://dashboard.render.com> → **New +** → **Blueprint**, connect GitHub and pick the
   `koresha-back` repository. Render reads `render.yaml` and proposes a web service called
   `koresha-api`.
2. It asks for one value, `DATABASE_URL`: paste the Neon connection string from step 1.
3. Click **Apply**. The first build takes a few minutes. When it shows **Live**, open
   `https://koresha-api.onrender.com/health` (use the address Render shows); it should answer
   `{"status":"ok"}`.

Everything else is already set in `render.yaml`: production mode, a generated `SECRET_KEY`,
`FRONTEND_ORIGINS=https://koreshi.vercel.app`, secure cookies, dev tokens off, and trusting proxy
headers so rate limits apply per visitor. If the site moves to another address, update
`FRONTEND_ORIGINS` in `render.yaml` and push.

## 4. Point the website at the API (Vercel)

In Vercel → your project → **Settings → Environment Variables**, add these for **Production**
(and **Preview** if you want preview deployments to work):

| Name | Value |
| --- | --- |
| `VITE_API_URL` | `/api/v1` |
| `API_PROXY_TARGET` | your Render address, e.g. `https://koresha-api.onrender.com` |
| `VITE_SITE_URL` | `https://koreshi.vercel.app` |
| `VITE_SHOW_DEMO_ACCOUNTS` | `true` while you are demoing, `false` for a real launch |

Then **Deployments → ⋯ → Redeploy** so the new values are built in.

## 5. Check it works

1. Open <https://koreshi.vercel.app>: technicians and categories load.
2. Sign in with a demo account, reload the page: you stay signed in.
3. Open the dashboard and sign out.

## 6. Technician verification: email codes and photos

New technicians must confirm their email with a 6-digit code, upload a profile photo and pin
their workshop on the map before an administrator can approve them. Two free services power this:

**Email codes: Brevo** (300 emails/day free; no domain needed)

1. Sign up at <https://www.brevo.com>. Under **Senders, domains & dedicated IPs → Senders**, add
   and verify the address the codes come from (for example your Gmail).
2. Under **SMTP & API → API keys**, create an API key (it starts with `xkeysib-`).

**Photos: Cloudinary** (free plan)

1. Sign up at <https://cloudinary.com>. On the dashboard, copy the **API environment variable**;
   it looks like `cloudinary://123456789:abcdef...@your-cloud-name`.

**Add them to Render:** open the `koresha-api` service → **Environment** → add:

| Name | Value |
| --- | --- |
| `BREVO_API_KEY` | the Brevo API key |
| `EMAIL_FROM_ADDRESS` | the sender address you verified in Brevo |
| `CLOUDINARY_URL` | the Cloudinary environment variable |

Save; Render redeploys. (These are listed in `render.yaml`, but Render only prompts for them when
a Blueprint is first created, so an existing service needs them added here.)

Without these settings, technician sign-up stops at the email step in production, by design:
codes and photos are never silently dropped.

Workshop locations need no setup: the browser asks the technician for permission and the profile
shows the point on an embedded Google Map, which needs no Google API key.

## 7. Main administrator

`jeromeboitenge@gmail.com` is the platform owner (`MAIN_ADMIN_EMAIL` in `app/core/config.py`; set
the variable in Render to change it). The API makes that account an active administrator on every
deploy and every sign-in, as long as it has proved the email is its own:

1. If the account doesn't exist yet, sign up at the site with that email (as a customer).
2. Sign out, choose **Forgot password?**, and reset the password with the emailed code. That verifies
   the email.
3. Sign in: you land in the administrator dashboard.

Signing up with the owner's email alone never grants admin rights, so nobody can claim it first.
A technician account with that email is never converted; use a separate email for technician work.

## 8. Emails and appointment reminders

Brevo's free plan sends 300 emails a day, so Koresha only emails what can't wait:

| Email | When |
| --- | --- |
| Verification code | A technician creates an account |
| Password reset code | Someone resets their password |
| Urgent repair request | A customer needs a repair within 24 hours (to the technician) |
| Appointment reminder | The day before an appointment (to both people), and when one within 24 hours is booked or cancelled |

Everything else (chat messages, status changes, reviews, verification results, admin alerts) appears
in the app under the notification bell. Users can switch the urgent emails off under
**Settings → Notifications**; account codes always go out. Demo accounts (`@demo.koresha`) are never
emailed.

**Reminders need a regular trigger.** While the API is awake it checks every 10 minutes, but Render's
free plan sleeps after 15 idle minutes. A free scheduler keeps reminders on time (and the API awake):

1. In Render → `koresha-api` → **Environment**, add `CRON_SECRET` with a long random value, e.g. the
   output of `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`. Save.
2. Sign up at <https://cron-job.org> (free) → **Create cronjob**:
   - URL: `https://koresha-api.onrender.com/api/v1/internal/reminders`
   - Schedule: every 15 minutes
   - Advanced → Request method: **POST**; Headers: `X-Cron-Secret` = the same value as in Render.
3. Save, then use **Test run**: the response should be `{"sent": 0}` (or the number of reminders sent).
   A 404 means the secret doesn't match.

## 9. Production readiness

### Remove the demo data before real customers arrive
The demo seed created fake technicians, reviews and a demo administrator whose password is public.
From this folder, with your Neon connection string:

```sh
DATABASE_URL='your-neon-connection-string' .venv/bin/python -m app.cleanup_demo          # dry run
DATABASE_URL='your-neon-connection-string' .venv/bin/python -m app.cleanup_demo --apply  # delete
```

The dry run lists what would be deleted and changes nothing. `--apply` asks you to type `DELETE`,
then removes every `@demo.koresha` account and everything belonging to it in one transaction. Real
accounts and the repair categories are kept. Afterwards set `VITE_SHOW_DEMO_ACCOUNTS=false` in Vercel.

### Automatic checks
Every push and pull request runs `.github/workflows/ci.yml`: lint, the test suite, and all database
migrations on a real PostgreSQL 17 (upgrade, full rollback, upgrade). See the **Actions** tab; a red
cross on a pull request means don't merge yet.

### Error monitoring (Sentry, free plan)
1. Sign up at <https://sentry.io> and create two projects: **FastAPI** (for the API) and **React**
   (for the site). Each shows a **DSN** (Settings → Client Keys).
2. Render → `koresha-api` → Environment: add `SENTRY_DSN` with the FastAPI project's DSN.
3. Vercel → Settings → Environment Variables: add `VITE_SENTRY_DSN` with the React project's DSN,
   then redeploy.

Sentry then emails you about new errors with the exact location in the code. No personal data
(IP addresses, cookies, request bodies) is sent.

### Backups
`.github/workflows/backup.yml` makes an encrypted backup every night at 03:30 Kigali time and keeps
each one for 30 days.

1. GitHub → this repository → **Settings → Secrets and variables → Actions → New repository secret**:
   - `BACKUP_DATABASE_URL`: your Neon connection string
   - `BACKUP_PASSPHRASE`: a long passphrase. **Store it in a password manager**: without it a backup
     can't be opened, and anyone with it can read customer data.
2. **Actions → Database backup → Run workflow** to make the first backup now.

To restore: download the artifact from the workflow run, then

```sh
gpg --decrypt koresha-YYYY-MM-DDTHHMMZ.dump.gpg > koresha.dump      # asks for the passphrase
pg_restore --clean --if-exists --no-owner --dbname 'TARGET-CONNECTION-STRING' koresha.dump
```

Restore into a new Neon branch first and check it, rather than straight over the live database.

### Uptime alerts
The cron-job.org job from step 8 already calls the API every 15 minutes, which also keeps the free
Render service awake. For an alert when the site is down, add a free monitor at
<https://uptimerobot.com> for `https://koresha-api.onrender.com/health` and
`https://koreshi.vercel.app`, with email alerts.

### Hosting plan
Render's free service sleeps when idle and is restarted at times. Before launch, upgrade
`koresha-api` to the **Starter** plan (about $7/month) in Render → Settings → Instance Type: no cold
starts, and the reminder loop runs continuously.

## Good to know

- **First visit can be slow.** Render's free service sleeps after 15 minutes without traffic; the
  next request wakes it in roughly 30–60 seconds. Upgrading the service to *Starter* (about
  $7/month) keeps it awake.
- **Automatic deploys.** Every push to `main` redeploys the API (`autoDeploy` in `render.yaml`).
  New migrations run on start.
- **Email.** Password-reset emails are not wired up yet; see "Not yet implemented" in the README.
- **Starting fresh for real users.** Create a new Neon database, run only
  `alembic upgrade head` (skip the seed), then create your administrator with
  `.venv/bin/python -m app.create_admin you@example.com "Your Name"` (it asks for a password),
  and set `VITE_SHOW_DEMO_ACCOUNTS=false`.
- **Later, with your own domain** (for example `koresha.com`): you can keep this setup, or serve the
  API at `api.koresha.com` and the site at `koresha.com`; then set `VITE_API_URL` to the API's
  full address and add the site to `FRONTEND_ORIGINS`.
