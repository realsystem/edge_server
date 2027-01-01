#!/usr/bin/env bash
# Install this commit with the role on THIS machine, twice, and check what a user would notice.
# For a throwaway machine (the CI runner): it resets the firewall and installs Docker and Tailscale.
set -euo pipefail
[[ "${CI:-}" == "true" ]] || { echo "This changes the machine it runs on: only for CI (CI=true)" >&2; exit 2; }
cd "$(dirname "$0")/../.."
repo=$PWD work=$(mktemp -d)
export ANSIBLE_COLLECTIONS_PATH="$work/collections" ANSIBLE_NOCOLOR=1

ansible-galaxy collection build ansible/collection --output-path "$work"
ansible-galaxy collection install "$work"/realsystem-edge_server-*.tar.gz -p "$ANSIBLE_COLLECTIONS_PATH"
git clone -q --bare . "$work/edge_server.git" # an actions/checkout clone is shallow and owned by somebody else
sudo mv "$work/edge_server.git" /srv/edge_server.git && sudo chown -R root: /srv/edge_server.git

cat > "$work/vars.yml" << EOF
edge_server_version: $(git rev-parse HEAD)
edge_server_repo_url: file:///srv/edge_server.git
edge_server_mqtt_pass: "$(openssl rand -hex 12)"
edge_server_firewall_allow:
  - {address: 192.0.2.7, port: 8443, proto: tcp, service: example}
EOF

site="$repo/ansible/examples/site.yml"
inventory() { # COMPONENT...
    local name
    printf 'edge_servers: {hosts: {localhost: {ansible_python_interpreter: /usr/bin/python3}}}\n'
    for name in "$@"; do printf '%s: {hosts: {localhost: {}}}\n' "$name"; done
}
inventory frigate mqtt > "$work/inventory.yml"
play() { # LOG OPTIONS...
    local log="$work/$1"
    shift
    ansible-playbook -i "$work/inventory.yml" -c local -e "@$work/vars.yml" "$@" 2>&1 | tee "$log"
}
expect() { # LOG PATTERN WHAT
    grep -qE "$2" "$work/$1" || { echo "FAILED: $3" >&2; exit 1; }
    echo "ok: $3"
}

echo "== a wrong version is refused"
if play bad.log "$site" -e edge_server_version=main; then exit 1; fi
expect bad.log 'must be a full commit id' "says what is wrong"
[[ ! -e /opt/edge-server ]]

echo "== check mode changes nothing"
play check.log "$site" --check --diff
expect check.log 'would run: first run on this host' "says what it would do"
[[ ! -e /opt/edge-server ]]

echo "== install"
play install.log "$site"
expect install.log 'failed=0' "installed and checked"
started=$(sudo docker inspect -f '{{.State.StartedAt}}' frigate)

echo "== again"
play again.log "$site"
expect again.log 'changed=0 .*failed=0' "the second run changes nothing"
[[ "$(sudo docker inspect -f '{{.State.StartedAt}}' frigate)" == "$started" ]]

echo "== a rule leaves the inventory"
sudo ufw status | grep -q '192.0.2.7'
play rule.log "$site" -e '{"edge_server_firewall_allow": []}'
if sudo ufw status | grep -q '192.0.2.7'; then exit 1; fi
[[ "$(sudo docker inspect -f '{{.State.StartedAt}}' frigate)" == "$started" ]]
echo "ok: the rule is gone and Frigate was not restarted"

echo "== the role mqtt is forgotten"
inventory frigate > "$work/inventory.yml"
if play forgotten.log "$site" -e '{"edge_server_firewall_allow": []}'; then exit 1; fi
expect forgotten.log 'edge_server_remove_components: \[mqtt\]' "refused, and says how to confirm"
sudo docker inspect mosquitto > /dev/null
inventory frigate mqtt > "$work/inventory.yml"

echo "== only looking"
play verify.log "$repo/ansible/examples/verify.yml" -e '{"edge_server_firewall_allow": []}'
expect verify.log 'changed=0 .*failed=0' "verify on its own"
