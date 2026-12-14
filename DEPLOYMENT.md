# Deploying Koresha

The API runs on **Render** (free web service, built from the `Dockerfile`), the database on
**Neon** (free PostgreSQL), and the website on **Vercel**. The website forwards `/api/v1/*` to the
API, so the browser only ever talks to the Vercel address and the login cookie keeps working in
every browser, including Safari and iPhones.

```
Browser ──► https://koresha.boitenge.com ──/api/v1/*──► https://koresha-api.onrender.com ──► Neon
```

Allow about 30 minutes. You need accounts on Neon, Render and Vercel (sign in with GitHub).

**Running it on your own server instead?** Skip to [Your own server (Docker)](#your-own-server-docker):
one command starts the database, the API and the website.
Moving only the API off Render (website stays on Vercel)? See
[Move the API to your own server (Docker Hub)](#move-the-api-to-your-own-server-docker-hub).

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
2. It asks for `DATABASE_URL`: paste the Neon connection string from step 1. It also asks for
   `PROXY_SECRET`: paste a long random value, e.g. from
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`, and keep it for step 4.
3. Click **Apply**. The first build takes a few minutes. When it shows **Live**, open
   `https://koresha-api.onrender.com/health` (use the address Render shows); it should answer
   `{"status":"ok"}`.

Everything else is already set in `render.yaml`: production mode, a generated `SECRET_KEY`,
`FRONTEND_ORIGINS=https://koresha.boitenge.com,https://koreshi.vercel.app` (the first address is
used for links in emails, so keep the public domain first), secure cookies, dev tokens off, and demo logins off
(`ALLOW_DEMO_LOGINS=false`: the `@demo.koresha` accounts can't sign in on production; set it to
`true` only on a temporary demo deployment). Rate limits count each visitor separately because the
website's proxy passes their address with `PROXY_SECRET`; a caller can't fake it. If the site moves to another address, update
`FRONTEND_ORIGINS` in `render.yaml` and push.

## 4. Point the website at the API (Vercel)

In Vercel → your project → **Settings → Environment Variables**, add these for **Production**
(and **Preview** if you want preview deployments to work):

| Name | Value |
| --- | --- |
| `VITE_API_URL` | `/api/v1` |
| `API_PROXY_TARGET` | your Render address, e.g. `https://koresha-api.onrender.com` |
| `PROXY_SECRET` | the same value as `PROXY_SECRET` on Render |
| `VITE_SITE_URL` | `https://koresha.boitenge.com` (the public address; required for search engines) |

Then **Deployments → ⋯ → Redeploy** so the new values are built in.

## 5. Check it works

1. Open <https://koresha.boitenge.com>: technicians and categories load.
2. Sign in, reload the page: you stay signed in.
3. Open the dashboard and sign out.
4. Open `/robots.txt` and `/sitemap.xml`: the sitemap lists every technician profile, with your
   `VITE_SITE_URL` address.

## 5b. Get found on Google and Bing

The site tells search engines what to index: technician profiles and service pages are rendered on
the server with their own titles, descriptions and structured data (ratings, prices, location);
dashboards and sign-in pages are marked `noindex`; `/sitemap.xml` lists every public page.

1. Go to <https://search.google.com/search-console>, **Add property** → **URL prefix** → your
   `VITE_SITE_URL`. Verify with the **HTML tag** method: copy the `content` value, add it to Vercel
   as `VITE_GOOGLE_SITE_VERIFICATION`, redeploy, then click **Verify**.
2. In Search Console → **Sitemaps**, submit `sitemap.xml`.
3. Do the same at <https://www.bing.com/webmasters> (it can import the property from Google).
4. Check a profile with Google's **Rich Results Test** (<https://search.google.com/test/rich-results>):
   it should find a *Local business* with its rating and a *Breadcrumb*.

New profiles appear in the sitemap within an hour. Indexing usually takes a few days to a few
weeks; a custom domain (e.g. `koresha.rw`) and links from other sites help the site rank higher.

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

**What administrators can do** (admin dashboard):
- **User management → Add person**: create a customer, technician or administrator. You get a
  temporary password once, to pass on privately; they change it under Settings → Security.
  Technicians you add still finish their profile and appear under **Verifications**.
- **Support**: find anyone and press **See their account** to see Koresha exactly as they do:
  their dashboard, requests, messages and settings. It is read-only (nothing can be changed or sent
  in their name), lasts 30 minutes (`SUPPORT_VIEW_MINUTES`), is written to the activity log, and
  shows as "Koresha support" in their signed-in devices. **Back to admin** returns to your account.
  **Reset password** signs them out everywhere and gives a new temporary password.
- Other administrators' accounts can't be opened or reset from the dashboard.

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

## 8b. Getting technicians paid

Koresha doesn't move money by itself yet; an administrator sends each payout by mobile money or bank
transfer and records it.

1. When a technician marks a repair complete, the customer is asked to confirm it. The amount
   (minus the platform fee, `PLATFORM_FEE_PERCENT`) becomes withdrawable once they confirm, or
   automatically after `AUTO_CONFIRM_DAYS` (3 by default) if they don't respond.
2. The technician adds a payout account (MTN MoMo, Airtel Money or bank) under **Earnings** and
   requests a withdrawal (at least RWF 1,000). Administrators get a notification.
3. In the admin dashboard → **Payouts**, send the money, then **Mark sent** with the transaction
   ID (or **Reject** with a reason, which returns the amount to the technician's balance). The
   technician is notified either way.

## 9. Production readiness

### Remove the demo data before real customers arrive
The demo seed created sample technicians, reviews and a demo administrator whose password is public.
Remove them before you open the site to real customers.

**From the dashboard (easiest):** sign in with your own administrator account (not the demo
admin), open **Demo data** in the admin menu, check the counts, type `DELETE` and confirm.

**From a terminal:** in this folder, with your Neon connection string:

```sh
DATABASE_URL='your-neon-connection-string' .venv/bin/python -m app.cleanup_demo          # dry run
DATABASE_URL='your-neon-connection-string' .venv/bin/python -m app.cleanup_demo --apply  # delete
```

The dry run lists what would be deleted and changes nothing. `--apply` asks you to type `DELETE`,
then removes every `@demo.koresha` account and everything belonging to it in one transaction. Real
accounts and the repair categories are kept. Both ways do the same thing and record it in the
admin activity log.

### Sample technicians while the marketplace is new
So the site doesn't look empty before real technicians join, add six **sample technicians**: admin
dashboard → **Demo data** → **Add sample technicians** (or `python -m app.seed --samples` on the
server; with Docker, `docker compose -f docker-compose.prod.yml exec api python -m app.seed --samples`).
It only adds rows and never changes existing data, so it is safe on the live site.

On the live site they are honest about what they are: each card and profile says **Sample profile**,
customers can't book or message them, they show no verified badge, completed jobs, reviews, phone or
map pin, they are listed after every real technician, Google doesn't index them, and the homepage
and category numbers leave them out. Remove them with the demo data (above) once enough real
technicians have joined.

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

Until both secrets exist, the nightly run is skipped with a yellow warning instead of failing; a
run started by hand fails, so you notice. If the database lives on your own server instead of Neon,
GitHub can't reach it: use the `pg_dump` cron job from "Useful commands" there.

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
`https://koresha.boitenge.com`, with email alerts.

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
  and sign in with it.
- **Later, with your own domain** (for example `koresha.com`): you can keep this setup, or serve the
  API at `api.koresha.com` and the site at `koresha.com`; then set `VITE_API_URL` to the API's
  full address and add the site to `FRONTEND_ORIGINS`.

---

## Move the API to your own server (Docker Hub)

GitHub builds the API image and pushes it to Docker Hub; your server only pulls and runs it. The
website stays on Vercel, and the database can stay on Neon, so no data has to move.

```
Browser ──► koresha.boitenge.com (Vercel) ──/api/v1/*──► api.koresha.boitenge.com (your server) ──► Neon
```

**1. Docker Hub** (<https://hub.docker.com>, free account):
- **Repositories → Create repository**: name `koresha-api`. Public is fine (the image holds no
  secrets; they stay in the server's `.env`). Private works too: then run `docker login` on the
  server once.
- **Account settings → Personal access tokens → Generate new token**, access **Read & Write**.
  Copy it: it is shown once.

**2. GitHub** → `koresha-back` → **Settings → Secrets and variables → Actions → New repository
secret**:
- `DOCKERHUB_USERNAME`: your Docker Hub user name
- `DOCKERHUB_TOKEN`: the token from step 1

(Using another repository name than `koresha-api`? Add it under the **Variables** tab as
`DOCKERHUB_REPOSITORY`.)

**3. Publish the image.** Every commit on `main` whose tests pass is pushed as
`<user>/koresha-api:latest` (and `:sha-<commit>`) by `.github/workflows/docker.yml`. To publish a
fixed version, tag it: `git tag v1.0.0 && git push origin v1.0.0` gives `:1.0.0`. You can also run
it by hand: **Actions → Docker image → Run workflow**. Check the image on Docker Hub → `koresha-api`
→ **Tags**.

**4. The server** (Ubuntu or Debian, Docker and the Compose plugin installed: `docker compose version`):

```sh
mkdir -p ~/koresha-api && cd ~/koresha-api
curl -fsSLO https://raw.githubusercontent.com/jeromeboitenge/koresha-back/main/docker-compose.server.yml
curl -fsSL https://raw.githubusercontent.com/jeromeboitenge/koresha-back/main/server.env.example -o .env
nano .env        # API_IMAGE=<user>/koresha-api:latest, and copy the rest from Render → Environment
docker compose -f docker-compose.server.yml up -d
curl http://127.0.0.1:4000/health     # {"status":"ok"} (also checks the database)
```

Copy `SECRET_KEY` from Render to keep everyone signed in, and `PROXY_SECRET` must match Vercel's.
The container applies database migrations itself when it starts.

**5. HTTPS.** Point a DNS `A` record such as `api.koresha.boitenge.com` at the server, then put a
reverse proxy in front of `127.0.0.1:4000`. Caddy gets the certificate by itself
(`/etc/caddy/Caddyfile`):

```
api.koresha.boitenge.com {
    reverse_proxy 127.0.0.1:4000
}
```

Or Nginx, then `certbot --nginx -d api.koresha.boitenge.com`:

```nginx
server {
    server_name api.koresha.boitenge.com;
    client_max_body_size 5m;
    location / {
        proxy_pass http://127.0.0.1:4000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Check `https://api.koresha.boitenge.com/health` in a browser.

**6. Switch over.**
1. Vercel → `koreshi` → **Settings → Environment Variables**: set `API_PROXY_TARGET` to
   `https://api.koresha.boitenge.com`, then **Deployments → ⋯ → Redeploy**.
2. Sign in on the site and open a dashboard to confirm it works.
3. cron-job.org (step 8): change the reminder URL to
   `https://api.koresha.boitenge.com/api/v1/internal/reminders`, and the uptime monitor's health URL.
4. If the phone app calls the API directly, point it at the new address in its next release.
5. When everything works for a day, suspend or delete the Render service.

**Updating** after new commits reach Docker Hub:

```sh
cd ~/koresha-api
docker compose -f docker-compose.server.yml pull && docker compose -f docker-compose.server.yml up -d
```

To roll back, set `API_IMAGE=<user>/koresha-api:sha-<older commit>` in `.env` and run `up -d`.
Logs: `docker compose -f docker-compose.server.yml logs -f api`.

**Database on the server instead of Neon** (optional): set `POSTGRES_PASSWORD` and
`DATABASE_URL=postgresql://koresha:<that password>@postgres:5432/koresha` in `.env`, copy the
data over once, then start with the `local-db` profile:

```sh
docker compose -f docker-compose.server.yml --profile local-db up -d postgres
pg_dump --no-owner -Fc 'your-neon-connection-string' > neon.dump      # needs postgresql-client 17
docker compose -f docker-compose.server.yml exec -T postgres pg_restore -U koresha -d koresha --no-owner < neon.dump
docker compose -f docker-compose.server.yml --profile local-db up -d
```

Then back it up yourself (see "Useful commands" below); the GitHub backup workflow only covers Neon.

---

## Your own server (Docker)

Everything runs in three containers on one server: PostgreSQL, the API (`Dockerfile` here) and the
website (`Dockerfile` in `koreshi`). Only the website is published, on `127.0.0.1:3000`; your
HTTPS reverse proxy sends `koresha.boitenge.com` to it, and the website forwards `/api/v1/*` to the
API inside Docker.

```
Browser ──HTTPS──► Nginx/Caddy ──► web :3000 ──/api/v1/*──► api :4000 ──► postgres
```

You need a Linux server with Docker and the Compose plugin (`docker compose version`), at least
1 GB of RAM (2 GB to build comfortably), and the domain's DNS `A` record pointing at the server.

**1. Get the code** (both repositories side by side):

```sh
mkdir -p ~/koresha && cd ~/koresha
git clone https://github.com/jeromeboitenge/koresha-back.git
git clone https://github.com/jeromeboitenge/koreshi.git
```

**2. Fill in the settings:**

```sh
cd ~/koresha/koresha-back
cp deploy.env.example .env
openssl rand -base64 36    # run three times: POSTGRES_PASSWORD, SECRET_KEY, PROXY_SECRET
nano .env
```

Add the Brevo, Cloudinary and `CRON_SECRET` values as in steps 6 and 8. `.env` stays on the
server: it is ignored by git.

**3. Build and start:**

```sh
docker compose -f docker-compose.prod.yml up -d --build
docker compose -f docker-compose.prod.yml ps      # all three "healthy" after a minute
curl -I http://127.0.0.1:3000                    # HTTP/1.1 200 OK
```

The API creates and updates the database tables itself on every start. The database starts empty
(no demo data): sign up on the site with `MAIN_ADMIN_EMAIL` and verify the email, and that account
becomes the administrator.

**4. Put HTTPS in front.** The reverse proxy **must set `X-Real-IP` itself** (overwriting what the
browser sent), because rate limits are applied per visitor IP.

Nginx (with a certificate from `certbot --nginx -d koresha.boitenge.com`):

```nginx
server {
    server_name koresha.boitenge.com;
    client_max_body_size 5m;
    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    listen 443 ssl;    # lines added by certbot
}
```

Or Caddy (gets the certificate by itself), in `/etc/caddy/Caddyfile`:

```
koresha.boitenge.com {
    reverse_proxy 127.0.0.1:3000 {
        header_up X-Real-IP {remote_host}
    }
}
```

**Updating** after new commits:

```sh
cd ~/koresha/koreshi && git pull
cd ~/koresha/koresha-back && git pull
docker compose -f docker-compose.prod.yml up -d --build
```

**Useful commands** (from `~/koresha/koresha-back`):

| What | Command |
| --- | --- |
| Logs | `docker compose -f docker-compose.prod.yml logs -f api web` |
| Make someone an admin | `docker compose -f docker-compose.prod.yml exec api python -m app.create_admin you@example.com "Your Name"` |
| Back up the database | `docker compose -f docker-compose.prod.yml exec -T postgres pg_dump -U koresha -Fc koresha > koresha-$(date +%F).dump` |
| Restore a backup | `docker compose -f docker-compose.prod.yml exec -T postgres pg_restore -U koresha -d koresha --clean --if-exists < koresha-DATE.dump` |

Put the backup command in a daily cron job and copy the files off the server. The API runs all the
time here, so appointment reminders go out without cron-job.org (step 8 is optional). If you
change `SITE_URL` or `GOOGLE_SITE_VERIFICATION`, rebuild with `up -d --build`: they are built into
the website.
