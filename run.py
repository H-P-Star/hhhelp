#!/usr/bin/env python3
import argparse
from hh_assistant.server import run

p = argparse.ArgumentParser(description="HH Operations Assistant")
p.add_argument("--host", default="0.0.0.0")
p.add_argument("--port", type=int, default=8080)
p.add_argument("--db", default="data/hh-assistant.db")
a = p.parse_args()
run(a.host, a.port, a.db)

