import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "..", "local-subagent-poller", "templates"))
sys.path.insert(0, os.path.join(
    HERE, "..", "..", "local-subagent-poller", "examples", "gateway"))
