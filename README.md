# Home Lab

Home lab configuration

Source: https://www.youtube.com/watch?v=U9tIwCmWctc

## Reverse proxy: Nginx Proxy Manager

Goal: reach LAN services at `https://<service>.home.example.com` with valid
Let's Encrypt certificates, **without opening any ports on the router**.

How it works:

1. A **wildcard certificate** (`*.home.example.com`) is issued with a
   **DNS-01 challenge**. Let's Encrypt checks a TXT record at your DNS
   provider instead of connecting to your network, so no port forwarding is
   needed.
2. **Local DNS** (router, Pi-hole, AdGuard Home…) resolves
   `*.home.example.com` to the LAN IP of the Docker host running NPM.
3. NPM receives the request on 443 and forwards it to the right
   container or IP:port.

### Prerequisites

- A domain you own, with DNS hosted at a provider NPM supports for DNS
  challenges (Cloudflare is the most common; DuckDNS also works for free).
- A Docker host with a static LAN IP (`192.168.68.101` in this setup).
- Ports 80, 443 and 81 free on that host.

### 1. Start NPM

```bash
cd nginx-proxy-manager
just init-env               # creates .env; adjust TZ if needed
just up
```

Open `http://192.168.68.101:81`, sign in and create the admin account when
prompted (older versions use `admin@example.com` / `changeme`).

### 2. Create a DNS API token

Cloudflare: *My Profile → API Tokens → Create Token → "Edit zone DNS"*
template, limited to your zone. Copy the token.

### 3. Request the wildcard certificate

In NPM: *SSL Certificates → Add SSL Certificate → Let's Encrypt*

- Domain names: `*.home.example.com` and `home.example.com`
- Enable **Use a DNS Challenge**, provider **Cloudflare**
- Credentials file content:
  ```
  dns_cloudflare_api_token = <your-token>
  ```
- Agree to the ToS and save. Renewals happen automatically.

### 4. Point local DNS at NPM

Add a wildcard record on your local DNS server:

| Record                | Type | Value            |
|-----------------------|------|------------------|
| `*.home.example.com`  | A    | `192.168.68.101` |

Pi-hole (v6) only does exact names through the UI. For a wildcard, set
`misc.dnsmasq_lines` to `address=/home.example.com/192.168.68.101`. You can
also add one Local DNS record per service.

Do **not** create these A records at the public DNS provider. The names
only need to resolve inside your LAN.

### 5. Add proxy hosts

*Hosts → Proxy Hosts → Add Proxy Host*:

- Domain: `npm.home.example.com` → forward to `192.168.68.101`, port `81`
  (now you can reach the admin UI over HTTPS)
- Domain: `<service>.home.example.com` → the service's IP/container and port
- SSL tab: pick the wildcard certificate, enable **Force SSL** and
  **HTTP/2**.
- Enable **Websockets Support** for apps that need it (Home Assistant,
  Portainer, etc.).

If a service runs in Docker on the same host, you can put it on the same
Docker network as NPM and forward to its container name instead of an IP.

### Notes

- `nginx-proxy-manager/data` and `nginx-proxy-manager/letsencrypt` hold the
  database and private keys. They are git-ignored, so back them up
  separately.
- Keep port 81 reachable only from the LAN.

## Ad blocking: Pi-hole

Pi-hole is a DNS server that answers `0.0.0.0` for ad and tracker domains.
Every device that uses it as its DNS server gets ads blocked.

### 1. Start Pi-hole

```bash
cd pihole
just init-env          # creates .env; set PIHOLE_HOST_IP
just up
just password          # set the web UI password
```

- DNS listens on `PIHOLE_HOST_IP:53` only. `systemd-resolved` already uses
  `127.0.0.53:53` on this host, so a `0.0.0.0:53` binding would clash.
- The web UI is on `http://<host>:8081/admin` (80/443 belong to NPM).
- Give the host a **DHCP reservation** on the router. If its IP changes,
  the container can't bind port 53 and won't start.

### 2. Test it before switching the network

```bash
just test                         # from pihole/; or: dig @192.168.68.106 doubleclick.net
```

`example.com` should return real IPs and `doubleclick.net` should return
`0.0.0.0`. Then point one device's DNS at the host by hand and browse
`https://d3ward.github.io/toolz/adblock` or `https://canyoublockit.com`.
Queries show up live under *Query Log* in the web UI.

### 3. Use it for the whole network

On the router (Deco app: *More → Advanced → DHCP Server*), set the
**primary DNS** to the Pi-hole host IP. Leave the secondary empty, or
clients will skip Pi-hole whenever they like. Clients pick up the change
when their DHCP lease renews (reconnect Wi-Fi to force it).

### Notes

- Change the password with `just password` (from `pihole/`) or in
  the web UI (*Settings → Web interface / API*). It's stored in
  `pihole/etc-pihole/pihole.toml`, not in `.env`. Don't set
  `FTLCONF_webserver_api_password` in the compose file: Pi-hole locks any
  setting that comes from an environment variable, so both of these would fail.
- Something legitimate broken? Find the domain in *Query Log* and allow it.
- Add more lists under *Lists*, then run `just gravity` (from `pihole/`).
- `pihole/etc-pihole` holds settings and logs and is git-ignored.
- If Pi-hole is down, devices that only use it lose DNS. Keep the host up,
  or add a second Pi-hole for redundancy.

## Remote access: Tailscale

Tailscale puts the Docker host on your tailnet, so you can reach it from
anywhere without opening router ports. This setup is **host access only**:
no subnet routes and no exit node, and tailnet DNS settings are ignored
(`--accept-dns=false`), so the host keeps using its own resolver.

### 1. Start Tailscale

```bash
cd tailscale
cp .env.example .env   # set TS_HOSTNAME and TS_AUTHKEY
just tailscale-up
just tailscale-status  # shows the node's 100.x.y.z IP
```

- Create the auth key in the admin console (*Settings → Keys → Generate
  auth key*). A one-off key is enough: after the first login the node
  identity lives in `tailscale/state/`, so you can clear `TS_AUTHKEY`.
- Without a key, run `docker exec tailscale tailscale up` and open the
  login URL it prints.
- In the admin console, consider *Disable key expiry* for this machine so
  it doesn't drop off the tailnet every 180 days.

### 2. Use it

From any device on the tailnet, use the host's Tailscale IP or MagicDNS name
(`home-nas.<tailnet>.ts.net`) instead of its LAN IP, e.g.
`http://home-nas:81` (NPM admin), `http://home-nas:8081/admin` (Pi-hole),
`https://home-nas:9443` (Portainer), `http://home-nas:8096` (Jellyfin),
or `ssh user@home-nas`.

### Notes

- The container uses host networking and kernel mode (`/dev/net/tun`), so
  it creates a real `tailscale0` interface on the host.
- `tailscale/state` holds the node's private key and is git-ignored.
- The `*.home.example.com` names resolve only via Pi-hole on the LAN, so
  they don't work over Tailscale in this setup.

## Password manager: Vaultwarden

Vaultwarden runs from `vault/docker-compose.yml`, with its data in
`vault/vw-data/` (git-ignored). Backups go to an encrypted restic
repository: see [vault/README.md](vault/README.md) for setup, backup
and restore (`just vault backup`, `just vault restore`).

## Home inventory: Homebox

Homebox keeps track of what you own: items, locations, warranties, receipts
and printable QR labels.

```bash
cd homebox
just init-env          # creates .env with a random API key pepper
just up
```

- Open `http://<host>:3100` and register. Then set
  `HBOX_OPTIONS_ALLOW_REGISTRATION=false` in `.env` and run `just up` again,
  so nobody else on the LAN can create an account.
- For HTTPS, add a proxy host in NPM (`homebox.home.example.com` → the host's
  IP, port `3100`, **Websockets Support** on) and set `HBOX_OPTIONS_HOSTNAME`
  to that name. Do this before printing QR labels, because they contain the
  URL.
- `homebox/data` holds the database and attachments and is git-ignored. Back
  it up together with `.env`, with the container stopped (`just down`), and
  always before bumping the image tag.
- `just optimize-photos --dry-run` shows how much space shrinking the stored
  JPEG photos to 2048 px would save; without the flag it asks, then does it.
  Homebox can stay running. Originals are saved in the git-ignored
  `homebox/photo-originals`, and `just optimize-photos --restore` puts them
  back. Add `--strip-gps` to remove the location from the photos it shrinks.

## Recipes and meal planning: Mealie

Mealie stores recipes (it can import them from a URL), meal plans and
shopping lists, with its data in a PostgreSQL container of its own.

```bash
cd mealie
just init-env          # creates .env with a random database password
just up
```

- Open `http://<host>:9925` and sign in with the default admin,
  `changeme@example.com` / `MyPassword`. Change its email and password right
  away: anyone on the LAN can reach that port. Signup is off
  (`ALLOW_SIGNUP=false`); add the rest of the household with invitation links
  from the admin settings.
- For HTTPS, add a proxy host in NPM (`mealie.home.example.com` → the host's
  IP, port `9925`) and set `BASE_URL` in `.env` to
  that address, then `just up` again.
- `mealie/pgdata` (the database) and `mealie/data` (images) are git-ignored.
  `just dump-db` writes a compressed SQL dump to `mealie/backups/`; Mealie's
  own backups (admin settings → Backups) go to `mealie/data/backups`. Take one
  before bumping the Mealie tag. Postgres reads `POSTGRES_PASSWORD` only on
  its first start, so keep `.env` with the backups.
- PostgreSQL is pinned to 17.x, the version Mealie documents. A patch bump
  (17.12 → 17.13) is only a new tag; a major one (18) needs a dump, an empty
  `pgdata/` and a restore.

## Local AI models: Ollama

Ollama runs AI models on the host. Homebox's photo import can use a vision
model from it instead of Google Gemini: no quota, and no photo leaves the
network. It is much slower without a GPU.

```bash
cd ollama
just init-env          # creates .env; OLLAMA_BIND picks who can reach the API
just up
just pull              # the import's vision model, qwen3-vl:8b-instruct (about 6 GB)
```

Then, from `homebox/`:

```bash
just import-photos ~/Pictures/garage -l Garage --provider ollama
```

or set `HOMEBOX_IMPORT_PROVIDER=ollama` in `homebox/.env`. When the import runs
on another machine, set `OLLAMA_URL=http://<host>:11434` there.

- The API on port 11434 has **no authentication**: anyone who reaches it can
  run, pull and delete models. Keep it on the LAN, with no NPM proxy host and
  no router port; set `OLLAMA_BIND=127.0.0.1` if only the host uses it.
- The 8b model needs about 8 GB of free RAM. On a smaller or CPU-only host use
  `qwen3-vl:4b-instruct` (about 3 GB): `just pull qwen3-vl:4b-instruct` and set
  `OLLAMA_MODEL` in `homebox/.env` (or pass `--model`). A smaller `--max-size`
  (e.g. 1024) also speeds it up.
- For an NVIDIA GPU, install the NVIDIA Container Toolkit and uncomment the
  `deploy:` block in `ollama/docker-compose.yml`.
- `just models` lists the pulled and loaded models, `just rm MODEL` deletes
  one. `ollama/data` holds the models and is git-ignored.

## Copying folders to the NAS

`nas-copy/copy_to_nas.py` copies a folder from a Mac to a mounted NAS share,
with a progress bar, and can resume after an interruption: see
[nas-copy/README.md](nas-copy/README.md).
