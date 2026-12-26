npm_dir := "nginx-proxy-manager"

# List available recipes
default:
    @just --list

# Start Nginx Proxy Manager in the background
npm-up:
    docker compose --project-directory {{npm_dir}} up -d

# Stop and remove the Nginx Proxy Manager container (data is kept)
npm-down:
    docker compose --project-directory {{npm_dir}} down

# Follow Nginx Proxy Manager logs
npm-logs:
    docker compose --project-directory {{npm_dir}} logs -f --tail=100

pihole_dir := "pihole"

# Start Pi-hole in the background
pihole-up:
    docker compose --project-directory {{pihole_dir}} up -d

# Stop and remove the Pi-hole container (data is kept)
pihole-down:
    docker compose --project-directory {{pihole_dir}} down

# Follow Pi-hole logs
pihole-logs:
    docker compose --project-directory {{pihole_dir}} logs -f --tail=100

# Check that Pi-hole resolves normal names and blocks ad domains
pihole-test ip="192.168.68.106":
    @echo "Normal domain (expect a real IP):"
    @dig +short @{{ip}} example.com
    @echo "Ad domain (expect 0.0.0.0):"
    @dig +short @{{ip}} doubleclick.net

homarr_dir := "homarr"

# Start Homarr in the background
homarr-up:
    docker compose --project-directory {{homarr_dir}} up -d

# Stop and remove the Homarr container (data is kept)
homarr-down:
    docker compose --project-directory {{homarr_dir}} down

# Follow Homarr logs
homarr-logs:
    docker compose --project-directory {{homarr_dir}} logs -f --tail=100

homebox_dir := "homebox"

# Start Homebox in the background
homebox-up:
    docker compose --project-directory {{homebox_dir}} up -d

# Stop and remove the Homebox container (data is kept)
homebox-down:
    docker compose --project-directory {{homebox_dir}} down

# Follow Homebox logs
homebox-logs:
    docker compose --project-directory {{homebox_dir}} logs -f --tail=100

mealie_dir := "mealie"

# Start Mealie and its database in the background
mealie-up:
    docker compose --project-directory {{mealie_dir}} up -d

# Stop and remove the Mealie containers (data is kept)
mealie-down:
    docker compose --project-directory {{mealie_dir}} down

# Follow Mealie and PostgreSQL logs
mealie-logs:
    docker compose --project-directory {{mealie_dir}} logs -f --tail=100

ollama_dir := "ollama"

# Start Ollama in the background
ollama-up:
    docker compose --project-directory {{ollama_dir}} up -d

# Stop and remove the Ollama container (pulled models are kept)
ollama-down:
    docker compose --project-directory {{ollama_dir}} down

# Follow Ollama logs
ollama-logs:
    docker compose --project-directory {{ollama_dir}} logs -f --tail=100

tailscale_dir := "tailscale"

# Start Tailscale in the background
tailscale-up:
    docker compose --project-directory {{tailscale_dir}} up -d

# Stop and remove the Tailscale container (node state is kept)
tailscale-down:
    docker compose --project-directory {{tailscale_dir}} down

# Follow Tailscale logs
tailscale-logs:
    docker compose --project-directory {{tailscale_dir}} logs -f --tail=100

# Show this node's Tailscale status and IPs
tailscale-status:
    docker exec tailscale tailscale status
    docker exec tailscale tailscale ip

# Vaultwarden backup and restore (just vault backup, just vault restore)
mod vault

# ---------------------------------------------------------------------------
# Component versions (each folder has its own .bumpversion.toml and VERSION)
# ---------------------------------------------------------------------------

components := "homarr homebox mealie media-server nginx-proxy-manager ollama pihole portainer rustdesk tailscale vault"

# Show the current version of every component
versions:
    @for c in {{components}}; do printf "%-22s %s\n" "$c" "$(cat $c/VERSION)"; done

# Bump a component's version, commit and tag it (part: major, minor or patch)
bump component part:
    bump-my-version bump {{part}} --config-file {{component}}/.bumpversion.toml

# Preview a component's version bump without changing anything
bump-dry component part:
    bump-my-version bump {{part}} --config-file {{component}}/.bumpversion.toml --dry-run --allow-dirty
