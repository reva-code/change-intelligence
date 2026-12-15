"""Make `localhost` work over both IPv4 and IPv6 for the local stack.

macOS resolves `localhost` to ::1 first. Some services listen only on 127.0.0.1 (LiteLLM, the engine, and the
Docker-published Grafana, Prometheus, Langfuse), so Safari's http://localhost:<port> fails for them; the Backstage
dev server listens only on ::1, so Docker containers (Prometheus' probe via host.docker.internal) cannot reach it.

This relays each missing family to the one the service has, on loopback only (nothing is exposed to the network):

    [::1]:4000 -> 127.0.0.1:4000     ...and the other IPv4-only ports
    127.0.0.1:3000 -> [::1]:3000     the Backstage UI

When a service is down the relay accepts and closes at once, so it still looks down. A port the relay cannot bind
(the service already listens on both families) is skipped. Run by launchd: see install_localhost_relay.sh.
"""
from __future__ import annotations

import asyncio
import logging
import socket

TO_IPV4 = (4000, 8790, 3001, 3100, 9090)     # LiteLLM, engine, Grafana, Langfuse, Prometheus
TO_IPV6 = (3000,)                            # Backstage UI (webpack dev server)

log = logging.getLogger("localhost-relay")


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


def _handler(target: str, port: int):
    async def handle(client_r: asyncio.StreamReader, client_w: asyncio.StreamWriter) -> None:
        try:
            up_r, up_w = await asyncio.wait_for(asyncio.open_connection(target, port), timeout=5)
        except (OSError, asyncio.TimeoutError):
            client_w.close()                  # service down: look down
            return
        await asyncio.gather(_pipe(client_r, up_w), _pipe(up_r, client_w))
    return handle


async def main() -> None:
    servers = []
    for listen, target, ports in (("::1", "127.0.0.1", TO_IPV4), ("127.0.0.1", "::1", TO_IPV6)):
        for port in ports:
            try:
                srv = await asyncio.start_server(_handler(target, port), listen, port,
                                                 family=socket.AF_INET6 if ":" in listen else socket.AF_INET)
            except OSError as e:
                log.warning("skip %s:%s (%s)", listen, port, e.strerror)
                continue
            servers.append(srv)
            log.info("relay %s:%s -> %s:%s", listen, port, target, port)
    if not servers:
        raise SystemExit("nothing to relay")
    await asyncio.gather(*(s.serve_forever() for s in servers))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(main())
