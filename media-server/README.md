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
| **Gluetun** *(disabled for now)* | VPN client container to route the stack's traffic | — | [Gluetun wiki](https://github.com/qdm12/gluetun-wiki) | [qmcgaw/gluetun](https://github.com/qdm12/gluetun) |

### Suggested setup order

1. **qBittorrent**: log in to the Web UI (the LinuxServer image prints a temporary admin password in `docker logs qbittorrent`), change the password and set the save path to `/downloads`.
2. **Radarr / Sonarr / Lidarr**: add qBittorrent as the download client (host `qbittorrent`, port `8080`) and set the root folders (`/movies`, `/tv`, `/music`).
3. **Prowlarr**: add your indexers, then add Radarr, Sonarr and Lidarr under *Settings → Apps* (hosts `radarr`, `sonarr`, `lidarr`) using each app's API key.
4. **Bazarr**: connect to Radarr and Sonarr with their API keys and choose subtitle providers and languages.
5. **Jellyfin**: create libraries pointing to `/data/movies` and `/data/tvshows`.

Containers share the `arr` compose network, so they reach each other by container name.

### Further reading

- [TRaSH Guides](https://trash-guides.info/): recommended quality profiles, naming schemes and folder layout for the *arr apps.
- [Servarr wiki](https://wiki.servarr.com/): shared documentation for Radarr, Sonarr, Lidarr and Prowlarr.
