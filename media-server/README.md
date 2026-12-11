# ARR Media Server

## Version 0.1.x
Is based on this video https://youtu.be/TJ28PETdlGE?si=bz2XjnuoMZ2mp7B0.

Used this compose file to start https://github.com/automation-avenue/arr-gluetun/blob/main/docker-compose.yml



## Components

All services run from `docker-compose.yml` using the [LinuxServer.io](https://docs.linuxserver.io/) images.
Config and media for each one live under `${ARR_ROOT}/<service>`.

| Component | Purpose | Port | Documentation | Image docs |
|---|---|---|---|---|
| **Prowlarr** | Indexer manager; pushes indexers to Radarr, Sonarr and Lidarr | 9696 | [Servarr wiki](https://wiki.servarr.com/prowlarr) · [Quick start](https://wiki.servarr.com/prowlarr/quick-start-guide) | [linuxserver/prowlarr](https://docs.linuxserver.io/images/docker-prowlarr/) |
| **Radarr** | Finds and manages movies | 7878 | [Servarr wiki](https://wiki.servarr.com/radarr) · [Quick start](https://wiki.servarr.com/radarr/quick-start-guide) | [linuxserver/radarr](https://docs.linuxserver.io/images/docker-radarr/) |
| **Sonarr** | Finds and manages TV series | 8989 | [Servarr wiki](https://wiki.servarr.com/sonarr) · [Quick start](https://wiki.servarr.com/sonarr/quick-start-guide) | [linuxserver/sonarr](https://docs.linuxserver.io/images/docker-sonarr/) |
| **Lidarr** | Finds and manages music | 8686 | [Servarr wiki](https://wiki.servarr.com/lidarr) · [Quick start](https://wiki.servarr.com/lidarr/quick-start-guide) | [linuxserver/lidarr](https://docs.linuxserver.io/images/docker-lidarr/) |
| **Bazarr** | Downloads subtitles for Radarr and Sonarr content | 6767 | [Bazarr wiki](https://wiki.bazarr.media/) · [Setup guide](https://wiki.bazarr.media/Getting-Started/Setup-Guide/) | [linuxserver/bazarr](https://docs.linuxserver.io/images/docker-bazarr/) |
| **qBittorrent** | Download client used by the *arr apps | 8080 (Web UI), 6881 (torrents) | [qBittorrent wiki](https://github.com/qbittorrent/qBittorrent/wiki) | [linuxserver/qbittorrent](https://docs.linuxserver.io/images/docker-qbittorrent/) |
| **Jellyfin** | Media server to stream the library | 8096 | [Jellyfin docs](https://jellyfin.org/docs/) · [Quick start](https://jellyfin.org/docs/general/quick-start) | [linuxserver/jellyfin](https://docs.linuxserver.io/images/docker-jellyfin/) |
| **Autoheal** | Restarts any container of this stack whose healthcheck turns unhealthy | none | [README](https://github.com/willfarrell/docker-autoheal) | [willfarrell/autoheal](https://hub.docker.com/r/willfarrell/autoheal) |
| **Gluetun** | VPN client; Prowlarr, Radarr, Sonarr, Lidarr, Bazarr and qBittorrent run inside its network | publishes the ports above | [Gluetun wiki](https://github.com/qdm12/gluetun-wiki) | [qmcgaw/gluetun](https://github.com/qdm12/gluetun) |

### Service URLs

Open these from the Docker host. From another machine on the LAN, replace `localhost` with the host's IP or hostname.

| Service | URL |
|---|---|
| Prowlarr | http://localhost:9696 |
| Radarr | http://localhost:7878 |
| Sonarr | http://localhost:8989 |
| Lidarr | http://localhost:8686 |
| Bazarr | http://localhost:6767 |
| qBittorrent | http://localhost:8080 |
| Jellyfin | http://localhost:8096 (HTTPS: https://localhost:8920, once HTTPS is turned on in Jellyfin) |

Gluetun has no web UI. Check it with `just vpn-ip` and `just vpn-logs`.

### Suggested setup order

0. **Gluetun**: fill the VPN settings in `.env` (see [VPN setup](#vpn-setup)), run `just up`, then `just vpn-ip` and check the IP belongs to the VPN, not your ISP.
1. **qBittorrent**: log in to the Web UI (the LinuxServer image prints a temporary admin password in `docker logs qbittorrent`), change the password and set the save path to `/downloads`.
2. **Radarr / Sonarr / Lidarr**: add qBittorrent as the download client (host `localhost`, port `8080`) and set the root folders (`/movies`, `/tv`, `/music`).
3. **Prowlarr**: add your indexers, then add Radarr, Sonarr and Lidarr under *Settings → Apps* (Prowlarr server `http://localhost:9696`; app servers `http://localhost:7878`, `:8989`, `:8686`) using each app's API key.
4. **Bazarr**: connect to Radarr and Sonarr (host `localhost`) with their API keys and choose subtitle providers and languages.
5. **Jellyfin**: create libraries pointing to `/data/movies` and `/data/tvshows`.

The VPN'd services share gluetun's network namespace, so they reach each other at `localhost:<port>`, not by container name.
If gluetun stops, they lose network access (a kill switch); autoheal restarts them once gluetun is back (see [Health checks and auto-restart](#health-checks-and-auto-restart)).
Jellyfin stays outside the VPN on the `arr` compose network so it can stream on the LAN.

## Health checks and auto-restart

Every container has a Docker healthcheck, and the `autoheal` service restarts any container labelled `autoheal=true` once it turns `unhealthy`.
Docker's own `restart: unless-stopped` only reacts to a container exiting, never to `unhealthy`, and `depends_on: restart: true` only applies when Compose itself restarts gluetun.

| Container | Healthcheck | Restarted after |
|---|---|---|
| Radarr, Sonarr, Lidarr, Prowlarr | `localhost:<port>/ping` **and** gluetun's health server `127.0.0.1:9999` | ~2.5 min unhealthy (30s × 5) |
| Bazarr, qBittorrent | web UI on `localhost:<port>/` **and** `127.0.0.1:9999` | ~2.5 min unhealthy (30s × 5) |
| Jellyfin | `localhost:8096/health` | ~2.5 min unhealthy (30s × 5) |
| Gluetun | its built-in `/gluetun-entrypoint healthcheck` **and** a real HTTPS request through the tunnel (`wget https://www.cloudflare.com/cdn-cgi/trace`), 30s × 6 | ~3 min unhealthy |

Why gluetun also makes an HTTPS request: its built-in check can stay `healthy` while a degraded VPN server drops most traffic (small packets pass, TLS handshakes stall). The apps then cannot resolve or reach anything (Radarr shows no search results) and nothing gets restarted. A full HTTPS request covers DNS, TCP and a TLS handshake with large packets, so autoheal restarts gluetun and it connects to another server.

Why the VPN'd apps also check `127.0.0.1:9999`: they share gluetun's network namespace, so that port answers only while gluetun is running in the same namespace and its tunnel is healthy.
If the tunnel stays down, or gluetun restarts and leaves the apps in an orphaned namespace with no network, the check fails and autoheal restarts the apps, which reattach to gluetun.
Short OpenVPN reconnects (`--ping-restart`) are shorter than the retry window, so they don't trigger restarts; gluetun already restarts its VPN by itself.

Autoheal only touches containers with the `autoheal=true` label, so other Compose projects on the same Docker host are left alone.

```sh
docker ps --filter label=autoheal=true   # health of each container
docker logs autoheal                     # which containers were restarted, and when
```

## Image versions

Every image in `docker-compose.yml` is pinned to an exact stable release, never `latest`.
Pinned on 2026-12-05. Check the links below every so often and bump the tag by hand.

| Service | Pinned image | Where to check for a new stable version |
|---|---|---|
| Radarr | `lscr.io/linuxserver/radarr:7.0.3.10918-ls329` | [Docker Hub tags](https://hub.docker.com/r/linuxserver/radarr/tags) · [Radarr releases](https://github.com/Radarr/Radarr/releases) |
| Sonarr | `lscr.io/linuxserver/sonarr:4.0.20.3014-ls8` | [Docker Hub tags](https://hub.docker.com/r/linuxserver/sonarr/tags) · [Sonarr releases](https://github.com/Sonarr/Sonarr/releases) |
| Prowlarr | `lscr.io/linuxserver/prowlarr:3.1.0.5799-ls171` | [Docker Hub tags](https://hub.docker.com/r/linuxserver/prowlarr/tags) · [Prowlarr releases](https://github.com/Prowlarr/Prowlarr/releases) |
| Bazarr | `lscr.io/linuxserver/bazarr:v1.6.2-ls375` | [Docker Hub tags](https://hub.docker.com/r/linuxserver/bazarr/tags) · [Bazarr releases](https://github.com/morpheus65535/bazarr/releases) |
| Lidarr | `lscr.io/linuxserver/lidarr:3.1.6.5079-ls51` | [Docker Hub tags](https://hub.docker.com/r/linuxserver/lidarr/tags) · [Lidarr releases](https://github.com/Lidarr/Lidarr/releases) |
| qBittorrent | `lscr.io/linuxserver/qbittorrent:5.3.1_v2.1.3-ls491` | [Docker Hub tags](https://hub.docker.com/r/linuxserver/qbittorrent/tags) · [qBittorrent news](https://www.qbittorrent.org/news) |
| Jellyfin | `lscr.io/linuxserver/jellyfin:12.4ubu2604-ls62` | [Docker Hub tags](https://hub.docker.com/r/linuxserver/jellyfin/tags) · [Jellyfin releases](https://github.com/jellyfin/jellyfin/releases) |
| Autoheal | `willfarrell/autoheal:1.2.0` | [Docker Hub tags](https://hub.docker.com/r/willfarrell/autoheal/tags) · [docker-autoheal](https://github.com/willfarrell/docker-autoheal) |
| Gluetun | `qmcgaw/gluetun:v3.41.3` | [Docker Hub tags](https://hub.docker.com/r/qmcgaw/gluetun/tags) · [Gluetun releases](https://github.com/qdm12/gluetun/releases) |

How to choose the tag:

- **LinuxServer images**: use the full `<app version>-ls<build>` tag. It is the tag that shares a digest with `latest` on Docker Hub.
  Skip tags containing `develop`, `nightly`, `development`, `beta` or `libtorrentv1`, and skip the `amd64-` / `arm64v8-` prefixes.
- **Gluetun**: use the newest `vX.Y.Z` release on GitHub that is not marked *Pre-release*. Skip `-rc` tags and `latest`, which is built from the main branch.

To upgrade, change the tag in `docker-compose.yml`, then run `docker compose pull && docker compose up -d`.
Read the release notes first, because a major version bump can migrate the config database.

## VPN setup

Gluetun supports two tunnel types, selected with `VPN_TYPE` in `.env`:

| `VPN_TYPE` | When to use | Settings it reads |
|---|---|---|
| `wireguard` (default) | Recommended. Reconnects faster and avoids the OpenVPN `--ping-restart` drops that knock the indexers offline. | `WIREGUARD_PRIVATE_KEY`, `WIREGUARD_ADDRESSES` (optional for ProtonVPN) |
| `openvpn` | Fallback if WireGuard doesn't work with your provider or network. | `OPENVPN_USER`, `OPENVPN_PASSWORD` |

`VPN_SERVICE_PROVIDER` and `SERVER_COUNTRIES` apply to both. Gluetun ignores the settings of the type you're not using, so you can keep both sets filled in `.env` and switch by changing only `VPN_TYPE`.

### Set up WireGuard (ProtonVPN)

1. Sign in at [account.protonvpn.com](https://account.protonvpn.com) and open **Downloads → WireGuard configuration**.
2. Give the key a name (e.g. `home-lab-gluetun`), choose platform **GNU/Linux** or **Router**, and pick any server; gluetun chooses its own server from `SERVER_COUNTRIES`. Leave **NAT-PMP (port forwarding)** off unless you plan to configure it in gluetun.
3. Click **Create** and copy the `PrivateKey` value from the `[Interface]` section. Proton shows it only once, so save the config file somewhere safe.
4. Set these in `.env`:

   ```sh
   VPN_SERVICE_PROVIDER=protonvpn
   VPN_TYPE=wireguard
   WIREGUARD_PRIVATE_KEY=<PrivateKey from the config>
   # Optional for ProtonVPN, which defaults to 10.2.0.2/32. Other providers: the Address line from the config
   WIREGUARD_ADDRESSES=
   SERVER_COUNTRIES="United States"
   ```

5. Recreate the stack and check the tunnel:

   ```sh
   just restart
   just vpn-logs   # look for "Wireguard setup is complete" and "Public IP address is ..."
   just vpn-ip     # must be a ProtonVPN IP, not your ISP's
   ```

For other providers, follow the provider's page in the [gluetun wiki](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers): most need both `WIREGUARD_PRIVATE_KEY` and `WIREGUARD_ADDRESSES`, and some don't support WireGuard through gluetun at all.

### Switch back to OpenVPN

1. Make sure `.env` has the OpenVPN credentials. For ProtonVPN these are the **OpenVPN / IKEv2 username and password** from *Account → OpenVPN / IKEv2 username*, not your Proton login:

   ```sh
   VPN_TYPE=openvpn
   OPENVPN_USER=<OpenVPN username>
   OPENVPN_PASSWORD=<OpenVPN password>
   ```

   You can leave `WIREGUARD_PRIVATE_KEY` in place; it is ignored while `VPN_TYPE=openvpn`.

2. Run `just restart`, then check with `just vpn-logs` (look for `Initialization Sequence Completed`) and `just vpn-ip`.

To return to WireGuard, set `VPN_TYPE=wireguard` and run `just restart` again.

### After switching

The apps share gluetun's network, so `just restart` (not only restarting gluetun) makes sure they all reconnect. If a VPN outage disabled the indexers, run *Test All Indexers* in Prowlarr (*Indexers* page) to re-enable them, then search the missing movies or episodes again in Radarr/Sonarr.

## VPN troubleshooting

### Check that the VPN is working

1. **Compare the public IPs.** Run these two commands; the IPs must be different.

   ```sh
   curl -s https://ifconfig.co/json   # on the host: your ISP's IP
   just vpn-ip                        # through gluetun: should be the VPN server's IP
   ```

   `just vpn-ip` should show a country that matches `SERVER_COUNTRIES` and a network (`asn_org`) that belongs to your VPN provider.

2. **Check from inside an app.** The VPN'd apps use gluetun's network, so they should report the same IP as `just vpn-ip`:

   ```sh
   docker exec qbittorrent curl -s https://ifconfig.co/json
   ```

3. **Read gluetun's logs** with `just vpn-logs`. A working connection logs:

   - `Initialization Sequence Completed` (OpenVPN), and
   - `Public IP address is x.x.x.x (<country>, ...)`.

   `docker ps` should also show gluetun as `healthy`.

4. **Test the kill switch.** With gluetun stopped, the apps must not reach the internet at all:

   ```sh
   docker stop gluetun
   docker exec qbittorrent curl -s --max-time 5 https://ifconfig.co   # must fail, never print your ISP IP
   docker start gluetun
   ```

   After gluetun starts, autoheal restarts the apps within about 3 minutes. To reconnect them right away, run `just restart`.

5. **Check what torrent peers see (optional).** Open [ipleak.net](https://ipleak.net), add its *Torrent Address detection* magnet link in qBittorrent (http://localhost:8080) and confirm the page shows the VPN IP.

### Common problems

| Symptom | Cause and fix |
|---|---|
| `just` fails with `failed to load environment file ... Error parsing line` | A value in `.env` has spaces. Quote it: `SERVER_COUNTRIES="United States"`. |
| `just vpn-ip` fails with `exit code 8` | `wget` got an HTTP error. IP lookup services such as ipinfo.io often answer `429 Too Many Requests` to shared VPN IPs. Run `docker exec gluetun wget -S -O- https://ifconfig.co/json` to see the status, or try another service. |
| gluetun keeps restarting or stays `unhealthy` | Check `just vpn-logs` for auth errors. With WireGuard, check `WIREGUARD_PRIVATE_KEY` (and `WIREGUARD_ADDRESSES` if your provider needs it). With OpenVPN, check `VPN_SERVICE_PROVIDER`, `OPENVPN_USER` and `OPENVPN_PASSWORD` in `.env`: many providers want the dedicated OpenVPN/service credentials, not your account login. |
| Indexers disabled in Prowlarr/Radarr, logs show `Resource temporarily unavailable` and gluetun logs `Inactivity timeout (--ping-restart)` | The OpenVPN tunnel keeps dropping, DNS fails during each reconnect, and Prowlarr backs off the indexers for hours. Use WireGuard (`VPN_TYPE=wireguard`). To re-enable the indexers right away, run *Test All Indexers* in Prowlarr, then search the missing items again in Radarr/Sonarr. |
| `Network unreachable` lines while connecting | Normal while gluetun sets up its routes. Ignore them if `Initialization Sequence Completed` follows. |
| A container keeps getting restarted (`docker logs autoheal`) | Its healthcheck keeps failing. For the VPN'd apps that usually means gluetun is unhealthy: fix gluetun first (`just vpn-logs`). Run the check by hand to see the error, e.g. `docker exec radarr curl -fsS http://127.0.0.1:9999`. |
| App web UIs don't load | The ports are published on gluetun, so the UIs are down whenever gluetun is down. Fix gluetun first, then `just restart`. |

### Further reading

- [TRaSH Guides](https://trash-guides.info/): recommended quality profiles, naming schemes and folder layout for the *arr apps.
- [Servarr wiki](https://wiki.servarr.com/): shared documentation for Radarr, Sonarr, Lidarr and Prowlarr.
