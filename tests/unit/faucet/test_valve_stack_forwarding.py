#!/usr/bin/env python3

"""Forward packets between hosts on a stack as links fail and are restored."""

import itertools
import unittest

import networkx

from c65of import ofproto as ofp
from c65of.lib import mac
from c65of.ofproto import ether, inet

from clib.stack_test_lib import StackTest
from faucet.config_parser_util import yaml_dump, yaml_load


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

    def check_moving_host(self):
        """A host is reached only at the last port it sent from"""
        for location in self.hosts:
            moved = location._replace(mac="0e:00:00:00:03:01", ip="10.0.0.250")
            self.mock_time(1)
            # In a stack, the switch the host is on learns that from its first packet, any
            # other switch that had it on a local port from its second, and the rest from
            # its third.
            for _ in range(3):
                self.broadcast(moved)
            for src in self.hosts:
                if src == location:
                    continue
                received = self.send(src, moved.mac, ether.ETH_TYPE_IP, moved.ip)
                self.assertEqual(
                    {(moved.dp_id, moved.port, moved.vid, moved.mac)},
                    set(received),
                    "from %s to %s" % (src, moved),
                )


class StackRingTest(StackLinkTest):
    """Test a ring of 4 switches"""

    def test_links(self):
        """Hosts reach each other whichever link is down"""
        self.start_stack(networkx.cycle_graph(4), {0: 1}, n_hosts=2)
        self.check_each_link(self.check_connectivity)

    def test_moving_host(self):
        """A host that moves to each port in turn is reached there whichever link is down"""
        self.start_stack(networkx.cycle_graph(3), {0: 1}, n_hosts=2)
        self.check_each_link(self.check_moving_host)


class StackGroupTest(StackLinkTest):
    """Test 2 switches that flood with group tables, with 2 links between them"""

    def test_links(self):
        """Hosts reach each other whichever link is down"""
        self.start_stack(
            networkx.path_graph(2),
            {0: 1},
            n_links=2,
            n_hosts=2,
            configure=lambda _topo: {
                "dp_options": {node: {"group_table": True} for node in range(2)}
            },
        )
        for table in self.network.tables.values():
            self.assertTrue(table.groups)
        self.check_each_link(self.check_connectivity)


class TrunkTest(StackLinkTest):
    """Test a string of 3 switches that are not stacked, but linked by tagged ports"""

    BRIDGE_LOCAL = (
        ("01:80:c2:00:00:0e", ether.ETH_TYPE_LLDP),
        ("01:80:c2:00:00:03", ether.ETH_TYPE_IEEE802_3),
    )

    def check_trunk(self, tagged):
        """Hosts reach each other as they move, but not with bridge local packets"""
        self.start_stack(
            networkx.path_graph(3), {}, n_hosts=2, tagged=tagged, trunk=True
        )
        self.assertEqual(2, self.links.number_of_edges())
        self.check_connectivity()
        self.check_moving_host()
        for src, (eth_dst, eth_type) in itertools.product(
            self.hosts, self.BRIDGE_LOCAL
        ):
            match = {
                "in_port": src.port,
                "vlan_vid": src.vid,
                "eth_src": src.mac,
                "eth_dst": eth_dst,
                "eth_type": eth_type,
            }
            delivered, _ = self.network.deliver(
                match, src.dp_id, self.down_ports, self.trunks
            )
            self.assertEqual([], delivered, "%s from %s" % (eth_dst, src))

    def test_untagged(self):
        """Untagged hosts reach each other"""
        self.check_trunk(tagged=False)

    def test_tagged(self):
        """Tagged hosts reach each other"""
        self.check_trunk(tagged=True)


class StackReloadTest(StackTest):
    """Reconfigure a running stack of 3 switches, whose links stay up"""

    def check_reload(self, change, dp_id, graph=None, n_links=1, new_link=None):
        """Change the config, and check that links stay up and hosts reach each other
        Args:
            change (func): changes the parsed config
            dp_id (int): a switch that has to warm start, if any
            graph (networkx.Graph): switches, and the links between them, if not a string
            n_links (int): number of links for each edge of the graph
            new_link (tuple): both ends of a link the change adds
        """
        config = yaml_load(
            self.start_stack(
                graph or networkx.path_graph(3),
                {0: 1},
                n_vlans=2,
                n_hosts=2,
                n_links=n_links,
            )
        )
        self.check_connectivity()
        change(config)
        self.reload(yaml_dump(config), "warm" if dp_id else None, dp_id)
        for _, _, ends in self.links.edges(data="ends"):
            for end_dp_id, port_no in ends:
                port = self.valves_manager.valves[end_dp_id].dp.ports[port_no]
                self.assertEqual(ends != new_link, port.is_stack_up(), ends)
        if new_link:
            self.report_ports(new_link, ofp.OFPPS_LIVE)
        self.converge()
        self.check_connectivity()

    def interfaces(self, config, dp_id):
        """Return the interfaces of a switch in a parsed config"""
        return config["dps"][self.topo.switches_by_id[dp_id - 1]]["interfaces"]

    def host_on(self, dp_id):
        """Return a host on a switch in the first VLAN"""
        return next(
            host for host in self.hosts if host.dp_id == dp_id and host.vlan == 0
        )

    def test_native_vlan(self):
        """A host on any switch changes VLAN"""
        for dp_id in (1, 2, 3):
            with self.subTest(dp_id=dp_id):
                if self.links is not None:
                    self.restart()

                def change(config, dp_id=dp_id):
                    port = self.host_on(dp_id).port
                    vlan = self.topo.vlan_name(1)
                    self.interfaces(config, dp_id)[port]["native_vlan"] = vlan

                self.check_reload(change, dp_id)
                self.assertEqual(5, [host.vlan for host in self.hosts].count(0))

    def restart(self):
        """Get ready to start another stack"""
        self.teardown_valves()
        self.network = None
        self.links_live = False

    def test_vlan_option(self):
        """An option of a VLAN changes"""

        def change(config):
            config["vlans"][self.topo.vlan_name(0)]["edge_learn_stack_root"] = False

        self.check_reload(change, 1)

    def test_delete_host(self):
        """The port of a host on the root is removed"""

        def change(config):
            del self.interfaces(config, 1)[self.host_on(1).port]

        self.check_reload(change, 1)
        self.assertEqual(11, len(self.hosts))

    def delete_link(self, first):
        """Remove one of the two links between the switches that are not the root"""

        def change(config):
            links = [ends for _, _, ends in self.links.edges(3, data="ends")]
            for dp_id, port in (min if first else max)(links):
                del self.interfaces(config, dp_id)[port]

        self.check_reload(change, 1, n_links=2)
        self.assertEqual(3, self.links.number_of_edges())

    def test_delete_primary_link(self):
        """The first of two links is removed"""
        self.delete_link(first=True)

    def test_delete_secondary_link(self):
        """The second of two links is removed"""
        self.delete_link(first=False)

    def test_delete_ring_link(self):
        """Any link of a ring is removed"""
        for link in range(3):
            with self.subTest(link=link):
                if self.links is not None:
                    self.restart()

                def change(config, link=link):
                    for dp_id, port in list(self.links.edges(data="ends"))[link][2]:
                        del self.interfaces(config, dp_id)[port]

                self.check_reload(change, None, graph=networkx.cycle_graph(3))
                self.assertEqual(2, self.links.number_of_edges())

    def add_link(self, *dp_ids):
        """Add a second link between two switches"""
        new_link = tuple((dp_id, 20) for dp_id in dp_ids)

        def change(config):
            for (dp_id, port), (peer, peer_port) in itertools.permutations(new_link):
                self.interfaces(config, dp_id)[port] = {
                    "stack": {
                        "dp": self.topo.switches_by_id[peer - 1],
                        "port": peer_port,
                    }
                }

        (other,) = {1, 2, 3} - set(dp_ids)
        self.check_reload(change, other, new_link=new_link)
        self.assertEqual(3, self.links.number_of_edges())

    def test_add_root_link(self):
        """A second link to the root is added"""
        self.add_link(1, 2)

    def test_add_link(self):
        """A second link between switches that are not the root is added"""
        self.add_link(2, 3)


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

    def test_exit_group(self):
        """A tunnel to a port on the same switch can output to a group too"""

        def configure(topo, ordered):
            rules = self.tunnel_rules(topo, self.LOCAL, ordered)
            port = self.host_port(topo, self.LOCAL)[1]
            for rule in rules[:-1]:
                output = rule["rule"]["actions"]["output"]
                tunnel = (output[0] if ordered else output)["tunnel"]
                tunnel["exit_instructions"] = [
                    {"failover": {"group_id": 1001, "ports": [port]}}
                ]
            return {
                "acl_options": {1: rules},
                "host_options": {self.SRC: {"acls_in": [1]}},
            }

        self.check_tunnels(configure, {(self.SRC, self.DST): [self.LOCAL]})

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
