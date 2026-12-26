#!/usr/bin/env python3

"""Check stacks of every small topology as they are reconfigured and as parts fail.

FAUCET's Valves run on a mock clock, and packets are forwarded through the flow
tables they produce between every pair of hosts.
"""

import itertools
import os
import random
import sys
import unittest
from collections import namedtuple

from concurrencytest import ConcurrentTestSuite, fork_for_tests
import networkx
from networkx.generators.atlas import graph_atlas_g

from c65of import ofproto as ofp
from c65of.lib import mac
from c65of.ofproto import ether

from clib.config_generator import StableDPIDTopoGenerator
from clib.valve_test_lib import ValveTestBases
from faucet.config_parser_util import yaml_dump, yaml_load

PortStatus = namedtuple("PortStatus", ("reason", "desc"))
PortDesc = namedtuple("PortDesc", ("port_no", "state"))
Host = namedtuple("Host", ("dp_id", "port", "vlan", "vid", "mac", "ip"))


class StackTest(ValveTestBases.ValveTestNetwork):
    """A stack of switches that forwards packets between hosts"""

    ROOT_UPDATE_TIME = 10

    hosts = None
    links = None
    down_ports = None
    down_dps = None
    first_root = None
    links_live = False

    def send_flows_to_dp_by_id(self, valve, flows, on_complete=None):
        """Once links are live, apply flows to reachable switches as they are sent"""
        if not self.links_live:
            super().send_flows_to_dp_by_id(valve, flows, on_complete)
            return
        if valve.dp.dp_id not in self.down_dps:
            self.apply_ofmsgs(valve.prepare_send_flows(flows), valve.dp.dp_id)
        if on_complete is not None:
            on_complete()

    def stack_config(self, graph, roots, n_vlans=1, n_links=1):
        """Return the topology and config of a stack with a host in each VLAN per switch"""
        serial = itertools.count()
        host_links = {}
        host_vlans = {}
        for host, (node, vlan) in enumerate(
            itertools.product(sorted(graph.nodes()), range(n_vlans))
        ):
            host_links[host] = [node]
            # Hosts in every VLAN but the first are tagged.
            host_vlans[host] = [vlan] if vlan else vlan
        dp_options = {
            node: {"hardware": "Open vSwitch TFM", "ignore_learn_ins": 0}
            for node in graph.nodes()
        }
        for node, priority in roots.items():
            dp_options[node]["stack"] = {"priority": priority}
        vlan_options = {}
        routers = None
        if n_vlans > 1:
            routers = {0: list(range(n_vlans))}
            for vlan in range(n_vlans):
                vlan_options[vlan] = {
                    "faucet_mac": self.faucet_mac(vlan),
                    "faucet_vips": ["10.%u.0.254/24" % vlan],
                }
        edges = list(graph.edges()) * n_links
        topo = StableDPIDTopoGenerator(
            "",
            "",
            "",
            len(graph),
            False,
            host_links,
            host_vlans,
            edges,
            dict.fromkeys(edges),
            start_port=1,
            get_serialno=lambda *_args: next(serial),
        )
        config = topo.get_config(
            n_vlans, dp_options=dp_options, vlan_options=vlan_options, routers=routers
        )
        return topo, config

    def connect_links(self, topo, n_vlans=1):
        """Bring up every link in the stack"""
        self.links_live = True
        self.down_ports = set()
        self.down_dps = set()
        self.hosts = []
        for host, ports in topo.create_port_maps()[1].items():
            vlan = host % n_vlans
            ((node, (port,)),) = ports.items()
            self.hosts.append(
                Host(
                    node + 1,
                    port,
                    vlan,
                    topo.vlan_vid(vlan) | ofp.OFPVID_PRESENT if vlan else 0,
                    "0e:00:00:00:01:%02x" % host,
                    "10.%u.0.%u" % (vlan, host + 1),
                )
            )
        self.links = networkx.MultiGraph()
        self.links.add_nodes_from(self.valves_manager.valves)
        for valve in self.valves_manager.valves.values():
            for port in valve.dp.stack_ports():
                peer = port.stack["dp"].dp_id
                if valve.dp.dp_id < peer:
                    ends = (
                        (valve.dp.dp_id, port.number),
                        (peer, port.stack["port"].number),
                    )
                    self.links.add_edge(valve.dp.dp_id, peer, ends=ends)
        self.converge()
        self.first_root = self.valves_manager.meta_dp_state.stack_root_name

    def start_stack(self, graph, roots, **options):
        """Configure a stack and bring up every link in it"""
        topo, config = self.stack_config(graph, roots, **options)
        self.setup_valves(config)
        self.connect_links(topo, options.get("n_vlans", 1))

    @staticmethod
    def faucet_mac(vlan):
        """Return the MAC address FAUCET routes a VLAN with"""
        return "0e:00:00:00:02:%02x" % vlan

    def hear_neighbour(self, _dp_id, port, now):
        """Record an LLDP packet from the other end of a link, to be acted on later"""
        port.dyn_stack_probe_info = {"last_seen_lldp_time": now, "stack_correct": True}

    def converge(self):
        """Exchange LLDP on working links for long enough to notice lost ones"""
        valves = self.valves_manager.valves
        dp = valves[self.DP_ID].dp
        interval = dp.lldp_beacon["send_interval"]
        max_lost = max(port.max_lldp_lost for port in dp.stack_ports())
        for _ in range(max_lost + 2):
            now = self.mock_time(interval)
            for _, _, ends in self.links.edges(data="ends"):
                for dp_id, port_no in ends:
                    port = valves[dp_id].dp.ports[port_no]
                    self.hear_neighbour(dp_id, port, now)
            self.valves_manager.valve_flow_services(now, "fast_state_expire")
            self.valves_manager.maintain_stack_root(now, self.ROOT_UPDATE_TIME)
        for _, _, ends in self.links.edges(data="ends"):
            for dp_id, port_no in ends:
                self.assertTrue(valves[dp_id].dp.ports[port_no].is_stack_up())
        for dp_id, port_no in self.down_ports:
            if dp_id not in self.down_dps:
                self.assertFalse(valves[dp_id].dp.ports[port_no].is_stack_up())

    def fail_link(self, ends):
        """Take down both ports of a stack link"""
        (src, _), (dst, _) = ends
        key = next(
            key for key, data in self.links[src][dst].items() if data["ends"] == ends
        )
        self.links.remove_edge(src, dst, key)
        self.down_ports.update(ends)
        for dp_id, port_no in ends:
            if dp_id not in self.down_dps:
                self.valves_manager.port_status_handler(
                    self.valves_manager.valves[dp_id],
                    PortStatus(
                        ofp.OFPPR_MODIFY, PortDesc(port_no, ofp.OFPPS_LINK_DOWN)
                    ),
                    self.mock_time(0),
                )

    def fail_switch(self, dp_id):
        """Disconnect a switch and take down its links"""
        self.down_dps.add(dp_id)
        self.valves_manager.valves[dp_id].datapath_disconnect(self.mock_time(0))
        for _, _, ends in list(self.links.edges(dp_id, data="ends")):
            self.fail_link(ends)
        self.links.remove_node(dp_id)

    def eligible_faults(self, roots):
        """Return the faults that leave the stack connected and with a root"""
        simple = networkx.Graph(self.links)
        bridges = {frozenset(edge) for edge in networkx.bridges(simple)}
        faults = [
            (self.fail_link, ends)
            for src, dst, ends in self.links.edges(data="ends")
            if frozenset((src, dst)) not in bridges
            or self.links.number_of_edges(src, dst) > 1
        ]
        if len(self.links) > 2:
            keep = set(networkx.articulation_points(simple))
            live_roots = {node + 1 for node in roots} - self.down_dps
            if len(live_roots) == 1:
                keep |= live_roots
            faults.extend(
                (self.fail_switch, dp_id) for dp_id in self.links if dp_id not in keep
            )
        return faults

    def send(self, src, eth_dst, eth_type, dst_ip):
        """Send a packet from a host, and return the hosts that receive it"""
        fields = {"eth_src": src.mac, "eth_dst": eth_dst}
        match = {
            **fields,
            "in_port": src.port,
            "vlan_vid": src.vid,
            "eth_type": eth_type,
        }
        if eth_type == ether.ETH_TYPE_ARP:
            match.update({"arp_spa": src.ip, "arp_tpa": dst_ip})
            fields.update({"arp_source_ip": src.ip, "arp_target_ip": dst_ip})
        else:
            match.update({"ipv4_src": src.ip, "ipv4_dst": dst_ip})
            fields.update({"ipv4_src": src.ip, "ipv4_dst": dst_ip})
        delivered, packet_ins = self.network.deliver(match, src.dp_id, self.down_ports)
        # Copies of a packet on redundant links tell the controller nothing new.
        learned = {
            (dp_id, port, pkt["vlan_vid"], pkt["eth_src"], pkt["eth_dst"])
            for dp_id, port, pkt in packet_ins
        }
        for dp_id, port, vid, eth_src, eth_dst in sorted(learned):
            self.rcv_packet(
                port,
                vid & ~ofp.OFPVID_PRESENT,
                {**fields, "eth_src": eth_src, "eth_dst": eth_dst},
                dp_id=dp_id,
                run_services=False,
            )
        if learned:
            self.run_valve_services(self.mock_time(0))
        return sorted(
            (dp_id, port, pkt["vlan_vid"], pkt["eth_dst"])
            for dp_id, port, pkt in delivered
        )

    def check_connectivity(self):
        """Verify each host reaches every other one, and only the ones it should"""
        hosts = [host for host in self.hosts if host.dp_id not in self.down_dps]
        gateways = "10.%u.0.254"
        # Unicasts can still be flooded where a host has to be learned again: by the
        # other switches of a routed stack, and by all of them once the root changes,
        # which waits for the rules on the host's own switch to time out.
        relearning = (
            len({host.vlan for host in hosts}) > 1
            or self.valves_manager.meta_dp_state.stack_root_name != self.first_root
        )
        # An unlearned unicast is flooded on every link to the next switch.
        redundant = len(set(self.links.edges())) < self.links.number_of_edges()
        for host in hosts:
            self.send(host, mac.BROADCAST_STR, ether.ETH_TYPE_ARP, gateways % host.vlan)
        for src in hosts:
            received = self.send(
                src, mac.BROADCAST_STR, ether.ETH_TYPE_IP, "255.255.255.255"
            )
            # The root reflects floods, so a sender can receive its own broadcast.
            reflected = (src.dp_id, src.port, src.vid, mac.BROADCAST_STR)
            if reflected in received:
                received.remove(reflected)
            self.assertEqual(
                sorted(
                    (dst.dp_id, dst.port, dst.vid, mac.BROADCAST_STR)
                    for dst in hosts
                    if dst != src and dst.vlan == src.vlan
                ),
                received,
                "broadcast from %s" % (src,),
            )
        for src, dst in itertools.permutations(hosts, 2):
            eth_dst = dst.mac if src.vlan == dst.vlan else self.faucet_mac(src.vlan)
            received = self.send(src, eth_dst, ether.ETH_TYPE_IP, dst.ip)
            msg = "unicast from %s to %s reached %s" % (src, dst, received)
            copies = received.count((dst.dp_id, dst.port, dst.vid, dst.mac))
            if redundant:
                self.assertGreaterEqual(copies, 1, msg)
            else:
                self.assertEqual(1, copies, msg)
            if not relearning:
                self.assertEqual(copies, len(received), msg)

    def tear_down_stack(self, graph, roots, kinds=("link", "switch"), **options):
        """Apply random faults until none is left, checking connectivity each time"""
        funcs = [getattr(self, "fail_%s" % kind) for kind in kinds]
        choose = random.Random(graph.name).choice
        self.start_stack(graph, roots, **options)
        self.check_connectivity()
        history = []
        while faults := [
            fault for fault in self.eligible_faults(roots) if fault[0] in funcs
        ]:
            func, arg = choose(faults)
            history.append((func.__name__, arg))
            with self.subTest(faults=history):
                func(arg)
                self.converge()
                self.check_connectivity()


def connected_graphs(min_nodes, max_nodes):
    """Return every connected graph of min_nodes to max_nodes nodes"""
    return [
        graph
        for graph in graph_atlas_g()
        if min_nodes <= len(graph) <= max_nodes and networkx.is_connected(graph)
    ]


class AtlasFaultTest(StackTest):
    """Tear down a stack of every connected graph of up to 6 switches"""

    @classmethod
    def add_tests(cls):
        """Add a switched and a routed test for each graph"""

        def generate(graph, n_vlans):
            return lambda self: self.tear_down_stack(graph, {0: 1}, n_vlans=n_vlans)

        for graph in connected_graphs(2, 6):
            for name, n_vlans in (("switched", 1), ("routed", 2)):
                setattr(
                    cls, "test_%s_%s" % (graph.name, name), generate(graph, n_vlans)
                )


class AtlasForwardTest(StackTest):
    """Forward packets through a stack of every connected graph of 7 switches"""

    @classmethod
    def add_tests(cls):
        """Add a test for each graph"""

        def generate(graph):
            def test(self):
                self.start_stack(graph, {0: 1})
                self.check_connectivity()

            return test

        for graph in connected_graphs(7, 7):
            setattr(cls, "test_%s" % graph.name, generate(graph))


class ReloadTest(StackTest):
    """Reconfigure a stack, put it back, and check that it still works

    The graphs are every connected graph of up to 6 switches, and spine and leaf
    networks of more.
    """

    SPINE_AND_LEAF_NODES = (8, 10)

    def change_vlan(self, topo, config):
        """Return the config with an untagged host on the second switch in another VLAN"""
        config = yaml_load(config)
        interfaces = config["dps"][topo.switches_by_id[1]]["interfaces"]
        interface = next(conf for conf in interfaces.values() if "native_vlan" in conf)
        self.assertEqual(topo.vlan_name(0), interface["native_vlan"])
        interface["native_vlan"] = topo.vlan_name(1)
        return yaml_dump(config)

    def reload_stack(self, graph, other_graph, n_links):
        """Change to and from a VLAN and a topology change, then forward packets"""
        options = {"n_vlans": 2, "n_links": n_links}
        topo, config = self.stack_config(graph, {0: 1}, **options)
        self.setup_valves(config)
        self.update_and_revert_config(config, self.change_vlan(topo, config), None)
        _, other_config = self.stack_config(other_graph, {0: 1}, **options)
        if other_config != config:
            self.update_and_revert_config(config, other_config, None)
        self.connect_links(topo, options["n_vlans"])
        self.check_connectivity()

    @classmethod
    def add_tests(cls):
        """Add tests with one and two links between switches for each graph"""

        def generate(*args):
            return lambda self: self.reload_stack(*args)

        graphs = {}
        for graph in connected_graphs(2, 6):
            graphs.setdefault(len(graph), []).append(graph)
        for nodes in cls.SPINE_AND_LEAF_NODES:
            for spines in range(1, nodes // 2 + 1):
                graph = networkx.complete_multipartite_graph(spines, nodes - spines)
                graph.name = "%u_spine_%u_leaf" % (spines, nodes - spines)
                graphs.setdefault(nodes, []).append(graph)
        for same_size in graphs.values():
            for graph, n_links in itertools.product(same_size, (1, 2)):
                setattr(
                    cls,
                    "test_%s_%u_links" % (graph.name, n_links),
                    generate(graph, same_size[0], n_links),
                )


class FatTreePodFaultTest(StackTest):
    """Tear down a pod of two aggregation switches, both roots, and two edge switches"""

    ROOTS = {0: 1, 2: 1}

    def hear_neighbour(self, dp_id, port, now):
        """Receive an LLDP packet from the other end of a link"""
        self.rcv_lldp(port, port.stack["dp"], port.stack["port"], dp_id)

    def test_switches(self):
        """Only switches fail"""
        self.tear_down_stack(networkx.cycle_graph(4), self.ROOTS, kinds=("switch",))

    def test_root(self):
        """The root fails, and the other candidate takes over"""
        self.start_stack(networkx.cycle_graph(4), self.ROOTS)
        self.check_connectivity()
        root = self.valves_manager.valves_by_name()[self.first_root]
        self.fail_switch(root.dp.dp_id)
        self.converge()
        self.assertNotEqual(
            self.first_root, self.valves_manager.meta_dp_state.stack_root_name
        )
        self.check_connectivity()

    def test_links(self):
        """Only links fail"""
        self.tear_down_stack(networkx.cycle_graph(4), self.ROOTS, kinds=("link",))

    def test_redundant_links(self):
        """Links fail where each pair of switches has two"""
        self.tear_down_stack(
            networkx.cycle_graph(4), self.ROOTS, kinds=("link",), n_links=2
        )

    def test_everything(self):
        """Links and switches fail where each pair of switches has two links"""
        self.tear_down_stack(networkx.cycle_graph(4), self.ROOTS, n_links=2)


AtlasFaultTest.add_tests()
AtlasForwardTest.add_tests()
ReloadTest.add_tests()

if __name__ == "__main__":
    loader = unittest.defaultTestLoader
    if len(sys.argv) > 1:
        tests = loader.loadTestsFromNames(sys.argv[1:], sys.modules[__name__])
    else:
        tests = loader.loadTestsFromModule(sys.modules[__name__])
    workers = len(os.sched_getaffinity(0))
    suite = ConcurrentTestSuite(tests, fork_for_tests(workers))
    sys.exit(not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful())
