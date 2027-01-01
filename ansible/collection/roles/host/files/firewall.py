"""Is the firewall exactly what it should be? UFW, and the chain for the ports Docker publishes (they bypass UFW).

Input on standard input, JSON: allow [{address, port, proto}], subnet ("" = whatever the deploy
detected), own_ports, frigate, mqtt, homeassistant, host_network, pxe, pxe_port. Exits with 1 and all
differences when there is any.
"""

import ipaddress
import json
import re
import subprocess
import sys

CHAIN = "EDGE-DOCKER-INPUT"
ENV = {"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}


def run(*argv):
    r = subprocess.run(argv, capture_output=True, text=True, env=ENV)
    if r.returncode:
        sys.exit(f"'{' '.join(argv)}' failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout


def source(address):
    """An address the way ufw shows it."""
    net = ipaddress.ip_network(address, strict=False)
    if net.prefixlen == 0:
        return "Anywhere"
    return str(net.network_address) if net.prefixlen == 32 else str(net)


def ufw_rules():
    lines = run("ufw", "status").splitlines()
    if not lines or lines[0] != "Status: active":
        sys.exit("UFW is not active")
    rules = set()
    for line in lines:
        m = re.match(r"^(\S.*?)\s+(ALLOW|DENY|REJECT|LIMIT)(?: (IN|OUT|FWD))?\s{2,}(\S.*?)(?:\s+#.*)?$", line)
        if m:
            to, action, direction, src = m.groups()
            rules.add((to, action if direction in (None, "IN") else f"{action} {direction}", src.strip()))
    return rules


def chain_rules(tool, table):
    """The rules of the chain in order, each as one line with the parts that decide."""
    rules = []
    for line in run(tool, "-w", "-t", table, "-S", CHAIN).splitlines():
        if not line.startswith("-A "):
            continue
        parts = []
        for name, option in (("from", "-s"), ("on", "-i"), ("state", "--ctstate"), ("dst", "--dst-type")):
            m = re.search(rf"(?<!\S){option} (\S+)", line)
            if m:
                parts.append(f"{name} {source(m[1]) if option == '-s' else m[1]}")
        port, proto = re.search(r"--ctorigdstport (\d+)", line), re.search(r"-p (\S+)", line)
        if port and proto:
            parts.append(f"{port[1]}/{proto[1]}")
        rules.append(" ".join(parts + [re.search(r"-j (\S+)", line)[1]]))
    return rules


def compare(what, want, actual):
    """Same rules, in the same order (within one group of ``want`` the order does not matter)."""
    flat = [rule for group in want for rule in group]
    found = [f"missing in {what}: {r}" for r in flat if r not in actual]
    found += [f"not wanted in {what}: {r}" for r in actual if r not in flat]
    if not found:
        start = 0
        for group in want:
            if sorted(actual[start : start + len(group)]) != sorted(group):
                return [f"the rules of {what} are in the wrong order"]
            start += len(group)
    return found


want = json.load(sys.stdin)
problems = []
allow = {(f"{r['port']}/{r.get('proto') or 'tcp'}", source(r["address"])) for r in want["allow"]}
# A port of another container belongs to its listed addresses only
only = sorted({port for port, _ in allow if int(port.split("/")[0]) not in want["own_ports"]})

docker = chain_rules("iptables", "filter")
subnet = next((r.split()[1] for r in docker if re.fullmatch(r"from \S+ RETURN", r)), "missing")
if want["subnet"] and subnet != source(want["subnet"]):
    problems.append(f"Docker's ports are open for {subnet}, not for {want['subnet']}")
established = next((r for r in docker if "ESTABLISHED" in r), "state RELATED,ESTABLISHED RETURN")
listed = [f"from {src} {port} RETURN" for port, src in sorted(allow)]
rest = ["on tailscale0 RETURN", "on docker0 RETURN", "on br+ RETURN"]
problems += compare("Docker's chain", [[established], listed, [f"from {subnet} RETURN"], rest, ["DROP"]], docker)

start = [[established], ["on lo RETURN", "on docker0 RETURN", "on br-+ RETURN"]] if only else []
closed = [
    [f"from {src} {port} RETURN" for port, src in sorted(allow) if port in only],
    [f"state DNAT {port} DROP" for port in only],
]
problems += compare("the closed ports", [*start, *closed], chain_rules("iptables", "mangle"))
jumps = [("iptables", "filter", "DOCKER-USER"), ("iptables", "mangle", "FORWARD")]
if subprocess.run(["ip6tables", "-w", "-t", "mangle", "-S"], capture_output=True, env=ENV).returncode == 0:
    closed6 = [f"{how} {port} DROP" for port in only for how in ("state DNAT", "dst LOCAL")]
    problems += compare("the closed ports over IPv6", [*start, closed6], chain_rules("ip6tables", "mangle"))
    jumps += [("ip6tables", "mangle", "FORWARD"), ("ip6tables", "mangle", "INPUT")]
for tool, table, name in jumps:
    first = [x for x in run(tool, "-w", "-t", table, "-S", name).splitlines() if x.startswith("-A ")][:1]
    if first != [f"-A {name} -j {CHAIN}"]:
        problems.append(f"{CHAIN} is not the first rule of {name} ({tool}, {table})")

rules = {("22/tcp", "ALLOW", "Anywhere"), ("22/tcp (v6)", "ALLOW", "Anywhere (v6)")}
rules |= {("Anywhere on tailscale0", "ALLOW", "Anywhere")}
rules |= {("Anywhere (v6) on tailscale0", "ALLOW", "Anywhere (v6)")}
if want["frigate"]:
    rules.add(("8971/tcp", "ALLOW", subnet))
if want["mqtt"]:
    rules.add(("1883/tcp", "ALLOW", subnet))
if want["homeassistant"]:
    rules.add(("8123/tcp", "ALLOW", subnet))
    if want["host_network"]:
        rules.add(("8123/tcp", "ALLOW", "172.16.0.0/12"))
rules |= {(port, "ALLOW", src) for port, src in allow}
actual = ufw_rules()
if want["pxe"]:  # these name the interface, which only the host knows
    ports = ("67/udp", "69/udp", "4011/udp", f"{want['pxe_port']}/tcp")
    for port in ports:
        found = {r for r in actual if r[0].startswith(f"{port} ") and " on " in r[0]}
        if not found:
            problems.append(f"missing in UFW: {port} for the network boot server")
        actual -= found
problems += [f"missing in UFW: {' '.join(r)}" for r in sorted(rules - actual, key=str)]
problems += [f"not wanted in UFW: {' '.join(r)}" for r in sorted(actual - rules, key=str)]
if problems:
    sys.exit("; ".join(problems))
print(f"{len(rules)} rules, as wanted")
