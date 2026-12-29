"""Deliberately failing fixture for the diff-only ERA001 gate (#5385).

The commented-out statements below MUST trigger ``ERA001`` so the gate has a
positive case that proves detection, not just a clean run. The gate's tests
copy this file into a temporary repository as newly added lines.
"""

VALUE = 1

# import os
# def helper(arg):
#     return arg * 2
# VALUE = 2
