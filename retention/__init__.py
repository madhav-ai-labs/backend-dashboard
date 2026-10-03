"""Retention, deletion and legal hold.

`service.py` moves items through their retention states and performs the one
destructive operation (purge); `holds.py` places and releases the preservation
obligations that outrank it. Nothing here is driven by billing: an expired
contract marks nothing for deletion, because entitlement state and data
lifecycle are different axes and coupling them turns a payment problem into
data loss.
"""
