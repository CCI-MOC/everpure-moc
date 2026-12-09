"""Sanity checks for ansible/group_vars/all/realms.yaml."""

import ipaddress
import itertools
import re
from pathlib import Path

import pytest
import yaml

REALMS_FILE = Path(__file__).parent.parent / "group_vars" / "all" / "realms.yaml"
REQUIRED = {
    "name",
    "interface_address",
    "s3_endpoint",
    "subnet_prefix",
    "subnet_vlan",
    "subnet_gateway",
    "dns_domain",
    "dns_nameservers",
}
# Optional per realm. When present, S3 gets its own server on this network.
S3_KEYS = {"interface_address", "subnet_prefix", "subnet_vlan", "subnet_gateway"}
NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
HOSTNAME_RE = re.compile(r"^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$")

REALMS = yaml.safe_load(REALMS_FILE.read_text())["realms"]
IDS = [r.get("name", f"index-{i}") for i, r in enumerate(REALMS)]


def net(realm):
    return ipaddress.ip_network(realm["subnet_prefix"], strict=True)


S3_REALMS = [r for r in REALMS if "s3_network" in r]
S3_IDS = [r["name"] for r in S3_REALMS]


def s3net(realm):
    return ipaddress.ip_network(realm["s3_network"]["subnet_prefix"], strict=True)


def networks():
    """Every (label, network, vlan, interface address) the realms use."""
    for r in REALMS:
        yield r["name"], net(r), r["subnet_vlan"], r["interface_address"]
        if "s3_network" in r:
            s3 = r["s3_network"]
            yield f"{r['name']} s3", s3net(r), s3["subnet_vlan"], s3["interface_address"]


@pytest.mark.parametrize("realm", S3_REALMS, ids=S3_IDS)
class TestS3Network:
    def test_keys(self, realm):
        keys = realm["s3_network"].keys()
        assert S3_KEYS <= keys, f"missing: {S3_KEYS - keys}"
        assert keys <= S3_KEYS, f"unknown: {keys - S3_KEYS}"

    def test_subnet_has_no_host_bits(self, realm):
        s3net(realm)

    def test_vlan(self, realm):
        vlan = realm["s3_network"]["subnet_vlan"]
        assert isinstance(vlan, int) and 1 <= vlan <= 4094, "invalid vlan_id"
        assert vlan != realm["subnet_vlan"], "S3 must be on a different VLAN from NFS"

    def test_addresses_in_subnet(self, realm):
        n = s3net(realm)
        s3 = realm["s3_network"]
        for label in ("interface_address", "subnet_gateway"):
            ip = ipaddress.ip_address(s3[label])
            assert ip in n, f"s3_network.{label} {ip} not in {n}"
            assert ip not in (n.network_address, n.broadcast_address), (
                f"s3_network.{label} {ip} is the network/broadcast address"
            )
        assert s3["interface_address"] != s3["subnet_gateway"], (
            "S3 interface address cannot be the network gateway"
        )

    # The NFS export rules allow the realm's NFS subnet. If the S3 subnet
    # overlapped it, S3 clients would be allowed NFS clients too.
    def test_separate_from_nfs_subnet(self, realm):
        assert not s3net(realm).overlaps(net(realm)), (
            f"S3 subnet {s3net(realm)} overlaps NFS subnet {net(realm)}"
        )


@pytest.mark.parametrize("realm", REALMS, ids=IDS)
class TestRealm:
    def test_required_keys(self, realm):
        assert REQUIRED <= realm.keys(), f"missing: {REQUIRED - realm.keys()}"

    def test_name(self, realm):
        assert NAME_RE.match(realm["name"]), "lowercase alphanumerics and '-' only"

    def test_subnet_has_no_host_bits(self, realm):
        net(realm)  # strict=True raises on e.g. 10.0.0.5/24

    def test_vlan_range(self, realm):
        vlan = realm["subnet_vlan"]
        assert isinstance(vlan, int) and 1 <= vlan <= 4094, "invalid vlan_id"

    def test_addresses_in_subnet(self, realm):
        n = net(realm)
        addrs = {
            "interface_address": realm["interface_address"],
            "subnet_gateway": realm["subnet_gateway"],
        }
        for i, dns in enumerate(realm["dns_nameservers"]):
            addrs[f"dns_nameservers[{i}]"] = dns
        for label, value in addrs.items():
            ip = ipaddress.ip_address(value)
            assert ip in n, f"{label} {ip} not in {n}"
            assert ip not in (n.network_address, n.broadcast_address), (
                f"{label} {ip} is the network/broadcast address"
            )

    def test_interface_not_gateway_or_dns(self, realm):
        ip = realm["interface_address"]
        assert ip != realm["subnet_gateway"], "Interface address cannot be network gateway"
        assert ip not in realm["dns_nameservers"], "Interface address and DNS address cannot be same"

    def test_dns_nameservers_nonempty_and_unique(self, realm):
        ns = realm["dns_nameservers"]
        assert isinstance(ns, list) and ns and len(ns) == len(set(ns))

    def test_hostnames(self, realm):
        assert HOSTNAME_RE.match(realm["s3_endpoint"]), realm["s3_endpoint"]
        assert HOSTNAME_RE.match(realm["dns_domain"]), realm["dns_domain"]


@pytest.mark.parametrize("key", ["name", "subnet_vlan", "interface_address", "s3_endpoint"])
def test_unique(key):
    values = [r[key] for r in REALMS]
    dupes = {v for v in values if values.count(v) > 1}
    assert not dupes, f"duplicate {key}: {dupes}"


def test_subnets_do_not_overlap():
    for (a, na, _, _), (b, nb, _, _) in itertools.combinations(networks(), 2):
        assert not na.overlaps(nb), f"{a} ({na}) overlaps {b} ({nb})"


# test_unique covers the NFS networks; these also count the S3 ones.
def test_vlans_unique_across_all_networks():
    vlans = [vlan for _, _, vlan, _ in networks()]
    dupes = {v for v in vlans if vlans.count(v) > 1}
    assert not dupes, f"duplicate VLANs: {dupes}"


def test_interface_addresses_unique_across_all_networks():
    addrs = [addr for _, _, _, addr in networks()]
    dupes = {a for a in addrs if addrs.count(a) > 1}
    assert not dupes, f"duplicate interface addresses: {dupes}"
