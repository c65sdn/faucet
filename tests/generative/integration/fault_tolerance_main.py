#!/usr/bin/env python3

"""Mininet tests for FAUCET fault-tolerance results.

 * must be run as root
 * you can run a specific test case only, by adding the class name of the test
   case to the command. Eg ./fault_tolerance_main.py FaucetFaultTolerance3DPTest

These check what needs real switches and controllers. How flows for every small
topology hold up to faults is checked by ../unit/test_fault_tolerance.py.

It is strongly recommended to run these tests via Docker, to ensure you have
all dependencies correctly installed. See ../docs/.
"""

import fault_tolerance_tests

from clib.clib_mininet_test_main import test_main

if __name__ == "__main__":
    test_main([fault_tolerance_tests.__name__])
