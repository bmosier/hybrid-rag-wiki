# Legacy Sync Worker

**RETIRED 2026-08-19.** Kept for its reversal path.

## Reaching archiver

`archiver` was served at `archiver.example.internal`, proxied to
198.51.100.10:8989 on the isolated VLAN behind the egress VPN gateway.

## Why it routed through the VPN

All outbound sync clients egressed through the dedicated VPN tunnel so the
primary WAN address never appeared in external logs.
