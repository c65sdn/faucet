#!/usr/bin/env python3

"""Forward packets between hosts on a stack as links fail and are restored."""

import itertools
import unittest

import networkx

from c65of import ofproto as ofp
from c65of.lib import mac
from c65of.ofproto import ether, inet

from clib.stack_test_lib import StackTest


class StackLinkTest(StackTest):
    """Base for tests that repeat a check as each link fails and is restored"""

    def check_each_link(self, check):
        """Check with every link up, with each link down in turn, and once it is restored"""
        check()
        for _, _, ends in list(self.links.edges(data="ends")):
            with self.subTest(link=ends):
                self.fail_link(ends)
                self.converge()
                check()
                self.restore_link(ends)
                self.converge()
                check()


class StackRingTest(StackLinkTest):
    """Test a ring of 4 switches"""

    def test_links(self):
        """Hosts reach each other whichever link is down"""
        self.start_stack(networkx.cycle_graph(4), {0: 1}, n_hosts=2)
        self.check_each_link(self.check_connectivity)


class StackTaggedStringTest(StackLinkTest):
    """Test tagged hosts on a string of 3 switches, with 2 links between each"""

    def setUp(self):
        self.start_stack(
            networkx.path_graph(3), {0: 1}, n_links=2, n_hosts=2, tagged=True
        )

    def check_tagged(self):
        """Hosts reach each other, and the root does not learn its own hosts again"""
        self.check_connectivity()
        for host in self.hosts:
            self.assertTrue(host.vid & ofp.OFPVID_PRESENT)
            match = {
                "in_port": host.port,
                "vlan_vid": host.vid,
                "eth_src": host.mac,
                "eth_dst": mac.BROADCAST_STR,
                "eth_type": ether.ETH_TYPE_IP,
            }
            _, packet_ins = self.network.deliver(match, host.dp_id, self.down_ports)
            if host.dp_id == 1:
                self.assertEqual([], [pkt for pkt in packet_ins if pkt[0] == 1])

    def test_links(self):
        """Hosts reach each other whichever link is down"""
        self.check_each_link(self.check_tagged)

    def test_cold_start(self):
        """Hosts reach each other after a switch cold starts with a link down"""
        self.check_tagged()
        self.fail_link(next(iter(self.links.edges(data="ends")))[2])
        self.converge()
        for dp_id in self.valves_manager.valves:
            with self.subTest(dp_id=dp_id):
                self.restart_switch(dp_id)
                self.converge()
                self.check_tagged()


class StackExternalLoopProtectTest(StackLinkTest):
    """Test loop_protect_external on 3 switches, with one external host on each"""

    N_HOSTS = 3

    def configure(self, topo):
        """Make the first host on each switch external"""
        return {
            "host_options": {
                host: {"loop_protect_external": host % self.N_HOSTS == 0}
                for host in topo.create_port_maps()[1]
            }
        }

    def check_protected(self):
        """Floods reach one external host, on the root, and never go between them"""
        internal = [host for host in self.hosts if not self.external(host)]
        external = [host for host in self.hosts if self.external(host)]
        self.assertEqual(3, len(external))
        root_external = [host for host in external if host.dp_id == 1]
        for host in self.hosts:
            expected = [other for other in internal if other != host]
            if host in internal:
                expected += root_external
            self.assertEqual(
                self.broadcast_to(expected), self.broadcast(host), "from %s" % (host,)
            )
        # The first unicast from a host can be flooded, until the root learns the host.
        for learned in (False, True):
            for src, dst in itertools.permutations(internal, 2):
                received = self.send(src, dst.mac, ether.ETH_TYPE_IP, dst.ip)
                if learned:
                    self.assertEqual(
                        {(dst.dp_id, dst.port, dst.vid, dst.mac)}, set(received)
                    )

    def external(self, host):
        """Return True if a host's port is external"""
        port = self.valves_manager.valves[host.dp_id].dp.ports[host.port]
        return port.loop_protect_external

    def check_links(self, roots, tagged=False):
        """Check protection whichever link is down"""
        self.start_stack(
            networkx.path_graph(3),
            roots,
            n_links=2,
            n_hosts=self.N_HOSTS,
            tagged=tagged,
            configure=self.configure,
        )
        self.check_each_link(self.check_protected)

    def test_untagged(self):
        """Untagged hosts are protected"""
        self.check_links({0: 1})

    def test_tagged(self):
        """Tagged hosts are protected"""
        self.check_links({0: 1}, tagged=True)

    def test_root_candidates(self):
        """Only the root floods to its external host, and not a switch that could be root"""
        self.check_links({0: 1, 1: 2})


class StackTunnelTest(StackLinkTest):
    """Test tunnels from an ACL, whose output is a dictionary or an ordered list"""

    SRC, LOCAL, DST, REMOTE_SRC = range(4)
    TOPOLOGIES = {
        "redundant links": (networkx.path_graph(2), 2),
        "ring": (networkx.cycle_graph(3), 1),
    }
    PROTOCOLS = (
        (ether.ETH_TYPE_IP, inet.IPPROTO_ICMP),
        (ether.ETH_TYPE_IPV6, inet.IPPROTO_ICMPV6),
    )

    @staticmethod
    def host_port(topo, host):
        """Return the switch index and port number of a host"""
        ((node, (port,)),) = topo.create_port_maps()[1][host].items()
        return node, port

    def tunnel_rules(self, topo, dst, ordered, allow=0, src=None):
        """Return ACL rules that tunnel ICMP to a host, or to the second switch if dst is None"""
        tunnel = {"type": "vlan", "tunnel_id": 200}
        if dst is None:
            tunnel["dp"] = topo.switches_by_id[1]
            tunnel["exit_instructions"] = [{"vlan_vid": topo.vlan_vid(0)}]
        else:
            node, port = self.host_port(topo, dst)
            tunnel.update({"dp": topo.switches_by_id[node], "port": port})
        output = {"tunnel": tunnel}
        rules = []
        for eth_type, ip_proto in self.PROTOCOLS:
            rule = {
                "dl_type": eth_type,
                "ip_proto": ip_proto,
                "actions": {"allow": allow, "output": [output] if ordered else output},
            }
            if src is not None:
                rule["in_port"] = self.host_port(topo, src)[1]
            rules.append({"rule": rule})
        return rules + [{"rule": {"actions": {"allow": 1}}}]

    def tunnelled(self, src, dst):
        """Return the ports that ICMP between two hosts is output to, by protocol"""
        src, dst = self.hosts[src], self.hosts[dst]
        ports = []
        for eth_type, ip_proto in self.PROTOCOLS:
            match = {
                "in_port": src.port,
                "vlan_vid": src.vid,
                "eth_src": src.mac,
                "eth_dst": dst.mac,
                "eth_type": eth_type,
                "ip_proto": ip_proto,
            }
            delivered, _ = self.network.deliver(match, src.dp_id, self.down_ports)
            ports.append(
                sorted((dp_id, port, pkt["vlan_vid"]) for dp_id, port, pkt in delivered)
            )
        return ports

    def check_tunnels(self, configure, expected):
        """Check where ICMP is delivered on each topology as each link fails
        Args:
            configure (func): returns config options, given the topology and output syntax
            expected (dict): hosts that receive ICMP, by its source and destination
        """

        def check():
            self.check_connectivity()
            for (src, dst), receivers in expected.items():
                ports = sorted(
                    (self.hosts[host].dp_id, self.hosts[host].port, 0)
                    for host in receivers
                )
                self.assertEqual(
                    [ports] * len(self.PROTOCOLS),
                    self.tunnelled(src, dst),
                    "from host %u to host %u" % (src, dst),
                )

        for name, (graph, n_links) in self.TOPOLOGIES.items():
            for ordered in (False, True):
                with self.subTest(topology=name, ordered=ordered):
                    if self.links is not None:
                        self.teardown_valves()
                        self.network = None
                    self.links_live = False
                    self.start_stack(
                        graph,
                        {0: 1},
                        n_links=n_links,
                        n_hosts=2,
                        configure=lambda topo, ordered=ordered: configure(
                            topo, ordered
                        ),
                    )
                    self.check_each_link(check)

    def test_port_acl(self):
        """Tunnel from ports on the same switch as the destination, and on another"""
        self.check_tunnels(
            lambda topo, ordered: {
                "acl_options": {1: self.tunnel_rules(topo, self.DST, ordered)},
                "host_options": {
                    self.SRC: {"acls_in": [1]},
                    self.REMOTE_SRC: {"acls_in": [1]},
                },
            },
            {
                (self.SRC, self.LOCAL): [self.DST],
                (self.REMOTE_SRC, self.LOCAL): [self.DST],
            },
        )

    def test_same_switch(self):
        """Tunnel to another port of the root"""
        self.check_tunnels(
            lambda topo, ordered: {
                "acl_options": {1: self.tunnel_rules(topo, self.LOCAL, ordered)},
                "host_options": {self.SRC: {"acls_in": [1]}},
            },
            {(self.SRC, self.DST): [self.LOCAL]},
        )

    def test_allow(self):
        """A tunnelled packet that is also allowed still reaches its destination"""
        self.check_tunnels(
            lambda topo, ordered: {
                "acl_options": {1: self.tunnel_rules(topo, self.DST, ordered, allow=1)},
                "host_options": {self.SRC: {"acls_in": [1]}},
            },
            {
                (self.SRC, self.LOCAL): [self.LOCAL, self.DST],
                (self.SRC, self.REMOTE_SRC): [self.DST, self.REMOTE_SRC],
            },
        )

    def test_dp_acl(self):
        """Tunnel from an ACL on a whole switch"""
        self.check_tunnels(
            lambda topo, ordered: {
                "acl_options": {
                    1: self.tunnel_rules(topo, self.DST, ordered, src=self.SRC)
                },
                "dp_options": {0: {"dp_acls": [1]}},
            },
            {
                (self.SRC, self.REMOTE_SRC): [self.DST],
                (self.LOCAL, self.REMOTE_SRC): [self.REMOTE_SRC],
            },
        )

    def test_switch_destination(self):
        """Tunnel to a switch, which forwards to each host as usual"""
        self.check_tunnels(
            lambda topo, ordered: {
                "acl_options": {1: self.tunnel_rules(topo, None, ordered)},
                "host_options": {self.SRC: {"acls_in": [1]}},
            },
            {
                (self.SRC, self.DST): [self.DST],
                (self.SRC, self.REMOTE_SRC): [self.REMOTE_SRC],
            },
        )


if __name__ == "__main__":
    unittest.main()
