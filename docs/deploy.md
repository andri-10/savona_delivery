# Deploying the hosted demo (free hosting)

For the developers who put the app online, and for the supervisor deciding where it runs. The
hosted demo **always runs `ROBOT_MODE=fake`** with the three fake robots of the `demo` profile:
the real robots are reachable only on the campus LAN (see
[field-test-checklist.md](field-test-checklist.md) and the README's "Real robots").

Facts about free tiers were checked on 2026-11-21 on the providers' own pages unless marked
otherwise. Free terms change often: check them again before you rely on one.

## 1. What the app needs from a host

| Need | Why | Consequence for the host |
|---|---|---|
| One **always-on worker** process (`python -m app.workers`) | It dispatches events, polls the robots every 2 s, runs the planner. It is not request-driven. | No platform that sleeps when idle or offers web services only. |
| **PostgreSQL 16** with `LISTEN/NOTIFY` and session advisory locks on a **direct connection** | Live updates (D3), the single-worker lock | No transaction-mode pooler (PgBouncer transaction mode), no database that scales to zero (it drops the LISTEN connection). |
| **SSE** through every proxy | Live parcel and fleet updates (D9): streams stay open up to 15 min, heartbeat every 15 s | Proxies must not buffer `text/event-stream` and must allow > 15 s idle. nginx is already set up (`proxy_buffering off`, 1 h timeout). |
| **Outbound SMTP** (587 STARTTLS or 465 TLS) | Verification codes at sign-up, password resets, optional notification emails | Hosts that block SMTP ports need an HTTP email API instead, which the app does not have (`NOTIFY_EMAIL=off` means nobody can verify a new account). |
| About **1–1.5 GB RAM**, < 1 GB disk for data | db, backend, worker, nginx, 3 fake robots (~60 MB each) | Very small instances (512 MB) do not fit. |
| HTTPS | The refresh cookie is `Secure` in production | A TLS proxy in front of nginx. |
| Docker Compose | `docker-compose.prod.yml` builds and runs everything | Easiest on a VM; PaaS would need each service set up separately. |

## 2. Options

| Option | Fits? | Free limits | Gotchas |
|---|---|---|---|
| **Oracle Cloud Always Free, Ampere A1 VM** | **Yes**, compose runs as is | Arm VMs with 2 OCPU and 12 GB RAM in total (one VM or two), 200 GB block storage, 10 TB egress/month; also two 1 GB AMD micro VMs. Always Free VMs only in the home region. | Sign-up needs a phone and a credit card ("not charged unless you upgrade"). **Idle VMs can be reclaimed**: over 7 days, 95th-percentile CPU, network and (A1) memory all under 20 %. Our stack uses ~1.5 GB, so size the VM at **1 OCPU / 6 GB** (memory ≈ 25 %). Port 25 is blocked; 587 and 465 are not. A1 capacity can be short in busy regions (third-party reports). |
| Google Cloud free tier, e2-micro | Barely | 1 e2-micro (2 shared vCPU at 25 %, **1 GB RAM**) in us-west1/us-central1/us-east1, 30 GB disk, **1 GB egress/month** | Needs swap to fit, US regions only, billing account with a card. 587/465 open. |
| Render | No | Free web services sleep after 15 min; free Postgres expires after 30 days | **No free background workers**; free instances **cannot send on SMTP ports** 25/465/587. |
| Koyeb | No | One free instance (0.1 vCPU, 512 MB), sleeps after 1 h idle; free Postgres 5 compute-hours/month, sleeps after 5 min | Web services only, no worker; too small. |
| Northflank Sandbox | No | 2 services + 2 jobs + 1 database, always on | We need about 6 services. |
| Fly.io, Railway | No | No free tier for new accounts (Fly: $1 trial for 7 days; Railway: $5 for 30 days, then $1/month) | Not free for something always on. |

Managed Postgres only matters if the database leaves the VM; it does not need to:
- **Neon** (free): 1 GB, scale-to-zero after 5 min, and the pooled endpoint has no LISTEN/NOTIFY.
- **Supabase** (free): 500 MB, paused after a week without activity. The direct connection is IPv6-only; the session pooler (port 5432) supports LISTEN and advisory locks.
- **Aiven** (free): 1 GB disk, 20 connections; may be powered off when inactive.

**Email relays** with a free tier:

| Relay | Free limit | SMTP |
|---|---|---|
| **Brevo** | 300 emails/day | `smtp-relay.brevo.com`, 587 (STARTTLS) or 465 |
| Resend | 100/day, 3,000/month | `smtp.resend.com`, user `resend`, password = API key; 587 or 465 |
| Mailjet | 200/day, 6,000/month | ports not checked |
| SMTP2GO | 1,000/month (daily cap from third-party snippets only) | 587, 465, 2525 |

Without a domain of your own (SPF/DKIM), mail may land in spam: tell testers to check it.

**HTTPS**, from simplest:
- **Caddy on the VM + a free `sslip.io` name**: `1-2-3-4.sslip.io` resolves to `1.2.3.4`, and Caddy gets a Let's Encrypt certificate by itself. Needs ports 80 and 443 open. Caddy streams SSE without buffering.
- **Cloudflare Tunnel (named)**: no open ports, but needs a domain on Cloudflare. Its proxy read timeout (125 s) is fine with our 15 s heartbeat. **Quick tunnels (`trycloudflare.com`) do not support SSE**: do not use them.

## 3. Recommendation

**One Oracle Cloud Always Free Ampere A1 VM (1 OCPU, 6 GB RAM, Ubuntu 24.04), running
`docker-compose.prod.yml` with the `demo` profile; Caddy on the VM with an `sslip.io` name for
HTTPS; Brevo for email.**

- It is the only free option that runs the stack unchanged: Postgres stays local (LISTEN/NOTIFY,
  advisory locks, nothing sleeps), the worker runs 24/7, the fake robots stay on the internal
  docker network.
- Every PaaS fails at least one hard need: no free always-on worker (Render, Koyeb, Fly,
  Railway), SMTP blocked (Render), too few services (Northflank).
- The images are multi-arch: every pinned base image has an `arm64` variant and every Python
  dependency installs from `aarch64` wheels (checked 2026-11-21). Build on the VM.
- Fallback: Google Cloud e2-micro with 2 GB of swap (slow, 1 GB egress a month).

Risks: the account needs a credit card and one person owning it (ideally the university's); the
idle-reclamation rule (keep the VM at 1 OCPU / 6 GB, check the usage graphs weekly); A1
capacity in the chosen home region (pick it carefully, it cannot change); deliverability of
email without a domain; free terms changing.

## 4. Step by step (Oracle Cloud + Caddy + Brevo)

### 4.1 Accounts (once)
1. Oracle Cloud: sign up for the free tier (phone + card). Choose the home region close to
   Italy (e.g. Milan or Frankfurt); Always Free VMs exist only there.
2. Brevo: create a free account, verify the sender address you will use as `SMTP_FROM`, and
   create an **SMTP key** (Transactional → SMTP & API). Note the SMTP login it shows.

### 4.2 The VM
1. Compute → Instances → Create: image **Ubuntu 24.04 (aarch64)**, shape **VM.Standard.A1.Flex**
   with **1 OCPU, 6 GB**; your SSH public key; a public IPv4 address.
2. Networking → the VCN's security list: add ingress rules for TCP **80** and **443** from
   `0.0.0.0/0` (22 is there already). Nothing else: the app publishes only nginx, on
   `127.0.0.1:8080`.
3. On the VM (`ssh ubuntu@<ip>`). Oracle's Ubuntu images also filter in iptables, so open the
   two ports there too:

   ```bash
   sudo iptables -I INPUT 5 -p tcp --dport 80 -m state --state NEW -j ACCEPT
   sudo iptables -I INPUT 5 -p tcp --dport 443 -m state --state NEW -j ACCEPT
   sudo netfilter-persistent save
   sudo apt-get update && sudo apt-get -y upgrade && sudo apt-get -y install unattended-upgrades git
   ```

4. Docker Engine and the compose plugin, from Docker's apt repository
   (https://docs.docker.com/engine/install/ubuntu/), then `sudo usermod -aG docker ubuntu` and
   log in again. `docker compose version` must print v2.

### 4.3 The app
1. Get the code. The repository is private (it must stay private: the robot manuals are
   proprietary): add a **read-only deploy key** to it and clone with that key.

   ```bash
   git clone git@github.com:<org>/savona-delivery.git && cd savona-delivery
   ```

2. Settings: `cp .env.production.example .env.production && chmod 600 .env.production`, then
   edit it. Every variable is documented there; the ones to set:
   - `POSTGRES_PASSWORD` (`openssl rand -hex 24`), `JWT_SECRET` (`openssl rand -hex 32`),
     `FERNET_KEY` (the Python one-liner at the top of the file);
   - `SMTP_HOST=smtp-relay.brevo.com`, `SMTP_PORT=587`, `SMTP_STARTTLS=true`, `SMTP_USER` and
     `SMTP_PASSWORD` (the Brevo login and SMTP key), `SMTP_FROM` (the verified sender);
   - `CORS_ORIGINS=https://<a-b-c-d>.sslip.io` (your IP with dashes);
   - leave `HTTP_BIND=127.0.0.1`, `HTTP_PORT=8080` and `NGINX_REAL_IP_FROM=172.16.0.0/12`
     (Caddy, on the host, is the only client of nginx, so nginx believes Caddy's
     `X-Forwarded-For`).

   The backend refuses to start with a placeholder secret, a default database password,
   `DEBUG=true`, Mailpit as SMTP host or SMTP credentials without TLS.
3. Build and start (the first build takes a few minutes on one OCPU):

   ```bash
   C="docker compose --env-file .env.production -f docker-compose.prod.yml --profile demo"
   $C up -d --build
   $C ps                                    # every service "healthy" after about 30 s
   curl -s http://127.0.0.1:8080/api/v1/health
   ```

4. Data: the campus map, the fake fleet and the energy equipment, then the first admin (no demo
   accounts in production):

   ```bash
   $C exec backend python -m app.seed
   $C exec -T backend python -m app.cli create-admin --email <admin email> --password-stdin <<< '<password, 10+ characters>'
   ```

   Couriers and customers sign up in the web app (the verification code arrives by email).

### 4.4 HTTPS with Caddy
1. `sudo apt-get -y install caddy` (Ubuntu's package, or Caddy's own repository for a newer
   one).
2. `/etc/caddy/Caddyfile`:

   ```
   <a-b-c-d>.sslip.io {
       reverse_proxy 127.0.0.1:8080
   }
   ```

3. `sudo systemctl reload caddy`. Caddy obtains the certificate on the first request. Open
   `https://<a-b-c-d>.sslip.io`: the web app loads; `/api/v1/health` answers `ok`.
4. Check the live updates through both proxies: log in as the admin in the browser and watch the
   network tab: `/api/v1/admin/stream` stays open and receives `: heartbeat` every 15 s.

### 4.5 Operating it
- **Logs**: `$C logs -f --tail 100 backend worker` (rotated: 3 × 10 MB per container).
- **Update**: `git pull && $C up -d --build` (the backend applies migrations on start; the worker
  waits for it).
- **Backups** (daily, kept 14 days), e.g. in `crontab -e`:

  ```
  15 3 * * * cd ~/savona-delivery && docker compose --env-file .env.production -f docker-compose.prod.yml exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > ~/backups/savona-$(date +\%F).dump && find ~/backups -name 'savona-*.dump' -mtime +14 -delete
  ```

  Restore into an empty database with `pg_restore -U <user> -d <db> --clean` through
  `$C exec -T db`.
- **Reset the demo** (deletes all data): `$C down -v && $C up -d`, then step 4.3.4 again.
- **Idle reclamation**: check the instance's CPU, network and memory graphs in the Oracle
  console once a week. CPU and outside network traffic stay low (the robots' traffic is inside
  docker), so memory is what must stay above 20 %: keep the VM at 6 GB, not 12.
- **Never** add `-f docker-compose.real.yml` on the hosted VM: the real robots are not reachable
  from there and must never be driven from the internet. `APP_ENV=prod` refuses `ROBOT_MODE=lan`
  or `cloud` without that file anyway.

## 5. What is (and is not) exposed

| | Reachable from the internet? |
|---|---|
| Web app and `/api/v1/*` (through Caddy → nginx) | Yes, HTTPS only |
| API docs (`/docs`) | No: served by the backend on :8000, which is not published |
| Postgres, backend :8000, worker | No: internal docker network only |
| Fake robots and their unauthenticated `/debug` endpoints | No: internal only (the e2e scenario and the demo script use them on a local stack) |
| SSH | Yes (port 22, key only) |

Secrets live only in `.env.production` on the VM (mode 600), never in git, logs or API answers.

## Sources (checked 2026-11-21)

Official pages unless marked otherwise:
- Oracle Always Free resources and reclamation: https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm, https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier.htm. A1 capacity shortages: third-party reports only.
- Google Cloud free tier and SMTP ports: https://docs.cloud.google.com/free/docs/free-cloud-features, https://docs.cloud.google.com/compute/docs/tutorials/sending-mail
- Render free tier: https://render.com/docs/free. Workers not free: a Render staff post on the community forum.
- Koyeb: https://www.koyeb.com/docs/reference/instances, https://www.koyeb.com/docs/databases
- Northflank: https://northflank.com/pricing · Fly.io: https://fly.io/docs/about/pricing/ · Railway: https://docs.railway.com/reference/pricing/free-trial
- Brevo SMTP: https://developers.brevo.com/docs/smtp-integration · Resend: https://resend.com/docs/send-with-smtp · Mailjet: https://www.mailjet.com/pricing/ · SMTP2GO: https://www.smtp2go.com/pricing/
- Cloudflare limits and quick tunnels: https://developers.cloudflare.com/fundamentals/reference/connection-limits/, https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/do-more-with-tunnels/trycloudflare/
- sslip.io / nip.io: https://sslip.io
