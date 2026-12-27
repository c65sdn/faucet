#!/usr/bin/env python3

"""Forward packets between hosts on a switch as it is reconfigured and learns hosts."""

import os
import unittest

import networkx

from c65of.ofproto import ether, inet

from clib.stack_test_lib import StackTest
from faucet.config_parser_util import yaml_dump, yaml_load


class SwitchTest(StackTest):
    """Base for tests of 4 hosts on a switch"""

    N_HOSTS = 4

    def start_switch(self, n_vlans=1, **options):
        """Start a switch, and return its parsed config"""
        return yaml_load(
            self.start_stack(
                networkx.path_graph(1),
                {},
                n_vlans=n_vlans,
                n_hosts=self.N_HOSTS // n_vlans,
                configure=lambda _topo: options,
            )
        )

    def interface(self, config, host):
        """Return the config of a host's port"""
        return config["dps"][self.topo.switches_by_id[0]]["interfaces"][
            self.hosts[host].port
        ]

    def learned(self):
        """Return the MAC addresses learned in the first VLAN"""
        vlan = self.valves_manager.valves[self.DP_ID].dp.vlans[self.topo.vlan_vid(0)]
        return set(vlan.dyn_host_cache)

    def receivers(self, src, eth_dst):
        """Return the ports that a unicast from a host is output to"""
        return [
            port for _, port, _, _ in self.send(src, eth_dst, ether.ETH_TYPE_IP, src.ip)
        ]


class ACLReloadTest(SwitchTest):
    """Change the ACLs of a running switch"""

    PORTS = (5001, 5002, 5003)

    @staticmethod
    def acl(blocked=(), allowed=(), default=None):
        """Return an ACL that blocks and allows TCP ports"""
        rules = [
            {
                "dl_type": ether.ETH_TYPE_IP,
                "ip_proto": inet.IPPROTO_TCP,
                "tcp_dst": port,
                "actions": {"allow": int(ports is allowed)},
            }
            for ports in (blocked, allowed)
            for port in ports
        ]
        if default is not None:
            rules.append({"actions": {"allow": default}})
        return [{"rule": rule} for rule in rules]

    def assert_blocked(self, blocked, src=0, dst=1):
        """Verify which TCP ports a host cannot reach on another"""
        src, dst = self.hosts[src], self.hosts[dst]
        reached = []
        for port in self.PORTS:
            match = {
                "in_port": src.port,
                "vlan_vid": src.vid,
                "eth_src": src.mac,
                "eth_dst": dst.mac,
                "eth_type": ether.ETH_TYPE_IP,
                "ip_proto": inet.IPPROTO_TCP,
                "tcp_dst": port,
            }
            delivered, _ = self.network.deliver(match, src.dp_id)
            if delivered:
                self.assertEqual([dst.port], [out_port for _, out_port, _ in delivered])
                reached.append(port)
        self.assertEqual(set(self.PORTS) - set(blocked), set(reached))

    def test_acl_lists(self):
        """Hosts are learned once allowed, and each ACL in a list applies"""
        config = self.start_switch(
            acl_options={
                "first": self.acl(blocked=[5003]),
                "second": self.acl(blocked=[5001], allowed=[5002]),
                "allow": self.acl(allowed=[65535], default=1),
                "deny": self.acl(blocked=[65535], default=0),
            },
            host_options={
                0: {"acls_in": ["allow"]},
                1: {"acl_in": "allow"},
                2: {"acl_in": "deny"},
                3: {"acl_in": "deny"},
            },
        )
        macs = [host.mac for host in self.hosts]
        for host in self.hosts:
            self.broadcast(host)
        self.assertEqual(set(macs[:2]), self.learned())
        self.assert_blocked([])
        self.interface(config, 2)["acl_in"] = "allow"
        self.reload(yaml_dump(config))
        self.interface(config, 0)["acls_in"] = ["first", "second", "allow"]
        self.reload(yaml_dump(config))
        for restart in (False, True):
            with self.subTest(restart=restart):
                if restart:
                    self.restart_switch(self.DP_ID)
                for host in self.hosts:
                    self.broadcast(host)
                self.assertEqual(set(macs[:3]), self.learned())
                self.assert_blocked([5001, 5003])
                self.assert_blocked([], src=1, dst=0)

    def test_optional_include(self):
        """An ACL changes when an optional file that overrides it is created or changes"""
        config = self.start_switch(
            acl_options={"test": self.acl(blocked=[5002], default=1)},
            host_options={0: {"acl_in": "test"}},
        )
        override = os.path.join(self.tmpdir, "acls.yaml")
        missing = os.path.join(self.tmpdir, "missing.yaml")
        config["include-optional"] = [override, missing]
        self.update_config(yaml_dump(config), reload_type=None)
        self.check_connectivity()
        self.assert_blocked([5002])
        for blocked in ([5001], [5001, 5003]):
            acls = {"test": self.acl(blocked=blocked, default=1)}
            with open(override, "w", encoding="utf-8") as override_file:
                override_file.write(yaml_dump({"acls": acls}))
            self.prom_inc(
                lambda: self.valves_manager.request_reload_configs(
                    self.mock_time(10), self.config_file
                ),
                "faucet_config_reload_warm_total",
            )
            self.assert_blocked(blocked)
        self.check_connectivity()


class ConfigReloadTest(SwitchTest):
    """Change the rest of the config of a running switch"""

    def config_changes(self):
        """Return whether each attempt to change the config succeeded, and its hashes"""
        changes = [event.get("CONFIG_CHANGE", {}) for event in self.get_events()]
        return [
            (change["success"], change["config_hash_info"]["hashes"])
            for change in changes
            if "success" in change
        ]

    def test_bad_config(self):
        """A switch carries on when its config is bad, until it is put back"""
        config = yaml_dump(self.start_switch())
        self.check_connectivity()
        ((success, hashes),) = self.config_changes()
        self.assertTrue(success)
        self.assertTrue(hashes)
        self.update_config("\t".join(("tabs", "are", "bad")), error_expected=1)
        self.assertEqual([(False, "")], self.config_changes())
        self.check_connectivity()
        self.update_config(config, reload_type="cold", reload_expected=False)
        self.assertEqual([(True, hashes)], self.config_changes())
        self.check_connectivity()

    def test_native_vlan(self):
        """Hosts change VLAN one at a time"""
        config = self.start_switch(n_vlans=2)
        self.check_connectivity()
        for host in (0, 2):
            self.interface(config, host)["native_vlan"] = self.topo.vlan_name(1)
            self.reload(yaml_dump(config))
            moved = self.hosts[host]
            for src in self.hosts:
                if src.vlan == 0:
                    self.assertNotIn(moved.port, self.receivers(src, moved.mac))
            self.check_connectivity()
        self.assertEqual([1] * self.N_HOSTS, [host.vlan for host in self.hosts])

    def test_permanent_learn(self):
        """A host's address cannot be taken once its port learns permanently"""
        config = self.start_switch(
            acl_options={
                "allow": ACLReloadTest.acl(allowed=[65535], default=1),
                "test": ACLReloadTest.acl(blocked=[5001], default=1),
            },
            host_options={0: {"acl_in": "allow"}},
        )
        self.interface(config, 0)["permanent_learn"] = True
        self.reload(yaml_dump(config))
        self.check_connectivity()
        owner, src, thief = self.hosts[:3]
        for change_acl in (False, True):
            with self.subTest(change_acl=change_acl):
                if change_acl:
                    self.interface(config, 0)["acl_in"] = "test"
                    self.reload(yaml_dump(config))
                self.assertEqual([src.port], self.receivers(owner, src.mac))
                self.broadcast(thief._replace(mac=owner.mac))
                self.assertEqual([owner.port], self.receivers(src, owner.mac))
                self.valves_manager.valve_flow_services(
                    self.mock_time(
                        10 * self.valves_manager.valves[self.DP_ID].dp.timeout
                    ),
                    "state_expire",
                )
                self.assertIn(owner.mac, self.learned())
                self.assertEqual([owner.port], self.receivers(src, owner.mac))


class MaxHostsTest(SwitchTest):
    """Test the limit on the hosts learned in a VLAN"""

    def start_limited(self, max_hosts):
        """Start a switch with a limit"""
        config = self.start_switch()
        config["vlans"][self.topo.vlan_name(0)]["max_hosts"] = max_hosts
        self.reload(yaml_dump(config), reload_type=None)

    def learn_bans(self):
        """Return the number of times that learning was banned"""
        valve = self.valves_manager.valves[self.DP_ID]
        valve.update_metrics(self.mock_time(10))
        labels = {"vlan": str(self.topo.vlan_vid(0))}
        self.assertEqual(
            len(self.learned()), self.get_prom("vlan_hosts_learned", labels=labels)
        )
        return self.get_prom("vlan_learn_bans", labels=labels)

    def test_over_limit(self):
        """Only the first hosts are learned, and they still reach each other"""
        self.start_limited(2)
        first, second = self.hosts[:2]
        for _ in range(2):
            for host in self.hosts:
                self.broadcast(host)
        self.assertEqual({first.mac, second.mac}, self.learned())
        self.assertGreater(self.learn_bans(), 0)
        self.assertEqual([second.port], self.receivers(first, second.mac))
        self.assertEqual([first.port], self.receivers(second, first.mac))

    def test_at_limit(self):
        """As many hosts as the limit are learned, on the port each is on"""
        max_hosts = 64
        self.start_limited(max_hosts)
        hosts = [
            self.hosts[1 + i % 3]._replace(mac="0e:00:00:00:04:%02x" % i)
            for i in range(max_hosts - 1)
        ]
        src = self.hosts[0]
        for host in [src] + hosts:
            self.broadcast(host)
        self.assertEqual({host.mac for host in [src] + hosts}, self.learned())
        self.assertEqual(0, self.learn_bans())
        for host in hosts:
            self.assertEqual([host.port], self.receivers(src, host.mac))


if __name__ == "__main__":
    unittest.main()
