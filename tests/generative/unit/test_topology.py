#!/usr/bin/env python3

"""Check stacks of every small topology as they are reconfigured and as parts fail.

FAUCET's Valves run on a mock clock, and packets are forwarded through the flow
tables they produce between every pair of hosts.
"""

import itertools
import os
import sys
import unittest

from concurrencytest import ConcurrentTestSuite, fork_for_tests
import networkx
from networkx.generators.atlas import graph_atlas_g

from clib.stack_test_lib import StackTest
from faucet.config_parser_util import yaml_dump, yaml_load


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

    def test_root_link(self):
        """A link to the root fails, where one candidate has priority over the other"""
        self.start_stack(networkx.cycle_graph(4), {0: 1, 2: 2})
        self.check_connectivity()
        self.fail_link(
            next(
                ends
                for src, dst, ends in self.links.edges(data="ends")
                if {src, dst} == {1, 4}
            )
        )
        self.converge()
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
