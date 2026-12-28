"""Measurement clients for online and offline workloads."""

from .bench import register_bench
from .proxy import register_proxy


def add_commands(subparsers):
    register_proxy(subparsers)
    register_bench(subparsers)
