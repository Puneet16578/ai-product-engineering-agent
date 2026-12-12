"""Sandbox collections platform.

A deliberately small application that the AI agent investigates and fixes.
It contains SEEDED BUGS (see docs/ARCHITECTURE.md, "Sandbox app"):
  1. dashboard._business_date buckets by UTC date instead of IST (Scenario 1).
  2. dashboard._net still counts fully reversed payments (Scenario 5).
"""
