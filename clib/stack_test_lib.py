"""Simulate a stack of switches that forwards packets as parts of it fail"""

import itertools
import random
from collections import namedtuple

import networkx

from c65of import ofproto as ofp
from c65of.lib import mac
from c65of.ofproto import ether

from clib.config_generator import StableDPIDTopoGenerator
from clib.valve_test_lib import ValveTestBases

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
    topo = None
    n_vlans = None
    trunks = None
    links_live = False

    def send_flows_to_dp_by_id(self, valve, flows, on_complete=None):
        """Once links are live, apply flows to reachable switches as they are sent"""
        if not self.links_live:
            super().send_flows_to_dp_by_id(valve, flows, on_complete)
            return
        flows = valve.prepare_send_flows(flows)
        if flows is None:
            # The switch has to reconnect, which update_config does.
            self.last_flows_to_dp[valve.dp.dp_id] = None
        elif valve.dp.dp_id not in self.down_dps:
            self.apply_ofmsgs(flows, valve.dp.dp_id)
        if on_complete is not None:
            on_complete()

    def stack_config(
        self,
        graph,
        roots,
        n_vlans=1,
        n_links=1,
        n_hosts=1,
        tagged=False,
        trunk=False,
        configure=None,
    ):
        """Return the topology and config of a stack
        Args:
            graph (networkx.Graph): switches, and the links between them
            roots (dict): stack priority of each switch that can be the root
            n_vlans (int): number of VLANs
            n_links (int): number of links for each edge of the graph
            n_hosts (int): number of hosts in each VLAN on each switch
            tagged (bool): tag hosts in the first VLAN, as well as in the others
            trunk (bool): link switches with every VLAN tagged, instead of stacking them
            configure (func): returns further options for get_config, given the topology
        """
        serial = itertools.count()
        host_links = {}
        host_vlans = {}
        for host, (node, _, vlan) in enumerate(
            itertools.product(sorted(graph.nodes()), range(n_hosts), range(n_vlans))
        ):
            host_links[host] = [node]
            host_vlans[host] = [vlan] if vlan or tagged else vlan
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
            dict.fromkeys(edges, list(range(n_vlans)) if trunk else None),
            start_port=1,
            get_serialno=lambda *_args: next(serial),
        )
        options = configure(topo) if configure else {}
        for node, node_options in options.pop("dp_options", {}).items():
            dp_options[node].update(node_options)
        config = topo.get_config(
            n_vlans,
            dp_options=dp_options,
            vlan_options=vlan_options,
            routers=routers,
            **options,
        )
        return topo, config

    def connect_links(self, topo, n_vlans=1):
        """Bring up every link between switches"""
        self.topo = topo
        self.n_vlans = n_vlans
        self.links_live = True
        self.down_ports = set()
        self.down_dps = set()
        self.trunks = {
            (node + 1, port): (topo.nodeInfo(peer)["switch_n"] + 1, peer_port)
            for node, name in topo.switches_by_id.items()
            for port, (peer, peer_port) in topo.ports[name].items()
            if topo.isSwitch(peer)
            and not self.valves_manager.valves[node + 1].dp.ports[port].stack
        }
        self.find_hosts()
        self.find_links()
        self.converge()
        self.first_root = self.valves_manager.meta_dp_state.stack_root_name

    def find_hosts(self):
        """Find the hosts whose ports are configured, and the VLAN each is in"""
        self.hosts = []
        vlans = {self.topo.vlan_vid(i): i for i in range(self.n_vlans)}
        for host, ports in self.topo.create_port_maps()[1].items():
            ((node, (port_no,)),) = ports.items()
            port = self.valves_manager.valves[node + 1].dp.ports.get(port_no)
            if port is None:
                continue
            native = port.native_vlan
            vid = (native or port.tagged_vlans[0]).vid
            vlan = vlans[vid]
            self.hosts.append(
                Host(
                    node + 1,
                    port_no,
                    vlan,
                    0 if native else vid | ofp.OFPVID_PRESENT,
                    "0e:00:00:00:01:%02x" % host,
                    "10.%u.0.%u" % (vlan, host + 1),
                )
            )

    def find_links(self):
        """Find the links between switches that are configured"""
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
        for ends in self.trunks.items():
            (src, _), (dst, _) = ends
            if src < dst:
                self.links.add_edge(src, dst, ends=ends)

    def reload(self, config, reload_type="warm", dp_id=None):
        """Change the config of the running switches, whose stack links stay up"""
        self.update_config(config, reload_type=reload_type, table_dpid=dp_id)
        self.find_hosts()
        self.find_links()

    def start_stack(self, graph, roots, **options):
        """Configure a stack, bring up every link in it, and return its config"""
        topo, config = self.stack_config(graph, roots, **options)
        self.setup_valves(config)
        self.connect_links(topo, options.get("n_vlans", 1))
        return config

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
        if not dp.stack_ports():
            return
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
        self.report_ports(ends, ofp.OFPPS_LINK_DOWN)

    def restore_link(self, ends):
        """Bring up both ports of a stack link that failed"""
        (src, _), (dst, _) = ends
        self.links.add_edge(src, dst, ends=ends)
        self.down_ports.difference_update(ends)
        self.report_ports(ends, ofp.OFPPS_LIVE)

    def report_ports(self, ends, state):
        """Report the state of both ports of a stack link to FAUCET"""
        for dp_id, port_no in ends:
            if dp_id not in self.down_dps:
                self.valves_manager.port_status_handler(
                    self.valves_manager.valves[dp_id],
                    PortStatus(ofp.OFPPR_MODIFY, PortDesc(port_no, state)),
                    self.mock_time(0),
                )

    def restart_switch(self, dp_id):
        """Reconnect a switch, which cold starts it with its failed ports down"""
        valve = self.valves_manager.valves[dp_id]
        valve.datapath_disconnect(self.mock_time(0))
        self.connect_dp(
            dp_id,
            [port for port in valve.dp.ports if (dp_id, port) not in self.down_ports],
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
        delivered, packet_ins = self.network.deliver(
            match, src.dp_id, self.down_ports, self.trunks
        )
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

    def broadcast(self, src):
        """Broadcast a packet from a host, and return the other hosts that receive it"""
        received = self.send(
            src, mac.BROADCAST_STR, ether.ETH_TYPE_IP, "255.255.255.255"
        )
        # The root reflects floods, so a sender can receive its own broadcast.
        reflected = (src.dp_id, src.port, src.vid, mac.BROADCAST_STR)
        if reflected in received:
            received.remove(reflected)
        return received

    @staticmethod
    def broadcast_to(hosts):
        """Return what broadcast returns when each host receives one copy"""
        return sorted(
            (dst.dp_id, dst.port, dst.vid, mac.BROADCAST_STR) for dst in hosts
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
            self.assertEqual(
                self.broadcast_to(
                    dst for dst in hosts if dst != src and dst.vlan == src.vlan
                ),
                self.broadcast(src),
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
