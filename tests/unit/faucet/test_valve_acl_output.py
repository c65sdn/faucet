#!/usr/bin/env python3

"""Test that ACL outputs do the same as a dictionary and as an ordered list."""

import unittest

from c65of import ofproto as ofp
from c65of.ofproto import ether

from clib.valve_test_lib import ValveTestBases
from faucet.config_parser_util import yaml_dump


class ACLOutputTestCase(ValveTestBases.ValveTestNetwork):
    """Compare the flows and groups of both forms of each output"""

    ETH_DST = {"eth_dst": "06:06:06:06:06:06"}
    OUTPUTS = (
        {"port": 2},
        {"ports": [2, 3]},
        {"set_fields": [ETH_DST]},
        {"set_fields": [{"ipv4_src": "192.0.2.0"}, {"ip_dscp": 46}], "port": 2},
        {"set_fields": [{"vlan_pcp": 2}]},
        {"vlan_vid": 123, "set_fields": [ETH_DST], "port": 2},
        {"vlan_vids": [123, 456], "set_fields": [ETH_DST], "port": 2},
        {"vlan_vids": [{"vid": 123, "eth_type": 0x88A8}, 456], "port": 2},
        {"swap_vid": 101},
        {"swap_vid": 101, "port": 2},
        {"pop_vlans": 1, "set_fields": [ETH_DST], "port": 2},
        {"failover": {"group_id": 1001, "ports": [2, 3]}},
    )
    FORWARDING = {"port", "ports", "failover"}
    ACTIONS = (
        {},
        {"allow": 0},
        {"allow": 1},
        {"allow": 1, "mirror": 3, "force_port_vlan": 1},
    )

    def setUp(self):
        self.setup_valves(self.acl_config({"port": 2}, {}))

    @staticmethod
    def acl_config(output, actions):
        """Return a config with an ACL that has an output"""
        match = {"vlan_vid": 100, "dl_type": ether.ETH_TYPE_IP}
        rule = {**match, "actions": {**actions, "output": output}}
        interfaces = {port: {"tagged_vlans": [100, 101]} for port in range(1, 5)}
        interfaces[1]["acls_in"] = ["test"]
        return yaml_dump(
            {
                "acls": {"test": [{"rule": rule}]},
                "vlans": {100: {}, 101: {}},
                "dps": {
                    "s1": {
                        "dp_id": 1,
                        "hardware": "GenericTFM",
                        "interfaces": interfaces,
                    }
                },
            }
        )

    def configured(self, output, actions):
        """Return the flows and groups that a config with an output leads to"""
        self.update_config(self.acl_config(output, actions), reload_type=None)
        table = self.network.tables[self.DP_ID]
        groups = {group: str(ofmsg) for group, ofmsg in table.groups.items()}
        return str(table), groups

    def test_same_flows(self):
        """Both forms of an output lead to the same flows, unlike any other output"""
        for actions in self.ACTIONS:
            distinct = []
            for output in self.OUTPUTS:
                with self.subTest(output=output, actions=actions):
                    as_dict = self.configured(output, actions)
                    as_list = self.configured(
                        [{key: value} for key, value in output.items()], actions
                    )
                    self.assertEqual(as_dict, as_list)
                    if actions.get("allow") or self.FORWARDING & output.keys():
                        self.assertNotIn(as_dict, distinct)
                        distinct.append(as_dict)

    def test_allow_after_drop(self):
        """A rewrite takes effect once allowed, having been in a rule that dropped"""
        output = {"set_fields": [{"eth_dst": "06:06:06:06:06:07"}]}
        self.assertNotIn("06:06:06:06:06:07", self.configured(output, {})[0])
        self.assertIn("06:06:06:06:06:07", self.configured(output, {"allow": 1})[0])

    def test_order(self):
        """A list outputs the packet as it is at that point"""
        self.configured([{"port": 2}, {"swap_vid": 101}, {"port": 3}], {})
        outputs = self.network.tables[self.DP_ID].get_port_outputs(
            {
                "in_port": 1,
                "vlan_vid": 100 | ofp.OFPVID_PRESENT,
                "eth_type": ether.ETH_TYPE_IP,
            }
        )
        vids = {
            port: [pkt["vlan_vid"] & ~ofp.OFPVID_PRESENT for pkt in pkts]
            for port, pkts in outputs.items()
        }
        self.assertEqual({2: [100], 3: [101]}, vids)


if __name__ == "__main__":
    unittest.main()
