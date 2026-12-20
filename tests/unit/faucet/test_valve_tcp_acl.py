#!/usr/bin/env python3
"""TCP ACL decisions through Valve's simulated OpenFlow pipeline."""

import unittest

from clib.valve_test_lib import DP1_CONFIG, ValveTestBases


class ValveTCPACLTest(ValveTestBases.ValveTestNetwork):
    """Exercise the same policy at each ACL attachment point."""

    def _check_acl(self, dp="", vlan="", port=""):
        self.setup_valves(f"""
dps:
    s1:
{DP1_CONFIG}
        {dp}
        interfaces:
            1:
                native_vlan: 100
                {port}
            2:
                native_vlan: 100
vlans:
    100:
        description: untagged
        {vlan}
acls:
    1:
        - rule:
            dl_type: 0x800
            ip_proto: 6
            tcp_dst: 5002
            actions:
                allow: 1
        - rule:
            dl_type: 0x800
            ip_proto: 6
            tcp_dst: 5001
            actions:
                allow: 0
        - rule:
            dl_type: 0x800
            ip_proto: 6
            tcp_dst: 1024/1024
            actions:
                allow: 0
        - rule:
            actions:
                allow: 1
""")
        table = self.network.tables[self.DP_ID]
        hosts = {1: self.P1_V100_MAC, 2: self.P2_V100_MAC}
        for ingress, mac in hosts.items():
            self.l2_learn_host(ingress, 100, mac)
        for ingress, egress in ((1, 2), (2, 1)):
            for dst, allowed in (
                (1023, True),
                (1024, False),
                (2047, False),
                (2048, True),
                (5001, False),
                (5002, True),
            ):
                with self.subTest(ingress=ingress, dst=dst):
                    match = {
                        "in_port": ingress,
                        "eth_src": hosts[ingress],
                        "eth_dst": hosts[egress],
                        "vlan_vid": 0,
                        "eth_type": 0x800,
                        "ip_proto": 6,
                        "tcp_dst": dst,
                    }
                    if allowed or (port and ingress == 2):
                        self.assertTrue(table.is_output(match, port=egress, vid=0))
                    else:
                        self.assertFalse(table.is_output(match))

    def test_port(self):
        """Port policy applies only to ingress on port one."""
        self._check_acl(port="acl_in: 1")

    def test_dp(self):
        """Datapath policy applies to both directions."""
        self._check_acl(dp="dp_acls: [1]")

    def test_vlan(self):
        """VLAN ingress policy applies to both member ports."""
        self._check_acl(vlan="acl_in: 1")

    def test_egress(self):
        """VLAN egress policy applies to both learned destinations."""
        self._check_acl(vlan="acl_out: 1")


if __name__ == "__main__":
    unittest.main()
