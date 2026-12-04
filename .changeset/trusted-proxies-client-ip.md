---
default: minor
---

New `auth.trusted_proxies` key: when the TCP peer is a listed proxy, the login throttle locks each client by the IP in `X-Forwarded-For` and the server log names that client on its request lines; every auth check still uses the TCP peer.
