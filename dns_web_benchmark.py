#!/usr/bin/env python3
"""Compare DNS latency and Firefox navigation timing by DNS transport.

Install:
    python -m pip install 'dnspython[doh]' selenium

Examples:
    python dns_web_benchmark.py dns --domains domains.txt --protocol do53 --repeats 5
    python dns_web_benchmark.py dns --domains domains.txt --protocol dot  --repeats 5
    python dns_web_benchmark.py dns --domains domains.txt --protocol doh  --repeats 5
    python dns_web_benchmark.py page --domains domains.txt --protocol doh --repeats 3
    # First point OS DNS to 127.0.0.1; then in terminal 1:
    sudo .venv/bin/python dns_web_benchmark.py stub --protocol dot \
        --output stub_dot.csv
    # In terminal 2, as your normal (non-root) user:
    python dns_web_benchmark.py page --domains domains.txt --protocol dot \
        --use-python-stub --repeats 3

PAGE MODE CHOICES:
  * 'stub' mode starts a Python UDP/TCP DNS server on 127.0.0.1:53 and forwards
    using the selected protocol. Configure OS DNS to 127.0.0.1 first.
    Binding port 53 usually needs privilege; use a separate terminal so Firefox
    itself runs as your normal unprivileged user. --output logs browser DNS queries.
    Use this stub for ALL 3 protocols to compare the same browser path.
  * 'page --use-python-stub': Disables Firefox's built-in DoH so it will use
    the OS resolver (expected to point to the stub). The stub must already run.
  * Without --use-python-stub: Firefox uses built-in DoH for protocol=doh; for
    do53 and dot Firefox delegates to the OS, which must already be configured
    to send using the specified transport. The protocol label never changes
    system DNS settings.
"""

import argparse
import csv
import random
import sys
import socketserver
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import dns.flags
import dns.message
import dns.query
import dns.rcode
import dns.resolver
import dns.rdatatype

CLOUDFLARE_RESOLVER_IP = "1.1.1.1"
CLOUDFLARE_DOT_HOST = "one.one.one.one"
CLOUDFLARE_DOH_URL = "https://cloudflare-dns.com/dns-query"

GOOGLE_RESOLVER_IP = "8.8.8.8"
GOOGLE_DOT_HOST = "dns.google"
GOOGLE_DOH_URL = "https://dns.google/dns-query"

DNS_COLUMNS = (
    "timestamp_utc", "protocol", "domain", "trial", "qtype", "latency_ms",
    "rcode", "truncated", "answer_rrs", "error", "dnssec_policy", "ad", "cd", "response_bytes", "dns_success",
)
STUB_COLUMNS = (
    "timestamp_utc", "protocol", "domain", "qtype", "latency_ms",
    "rcode", "error",
)
PAGE_COLUMNS = (
    "timestamp_utc", "protocol", "dns_path", "domain", "trial", "final_url",
    "load_ms", "dom_content_loaded_ms", "ttfb_ms", "dns_ms", "connect_ms",
    "resource_count", "error",
)


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def domains_from_file(path):
    domains = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            value = line.partition("#")[0].strip()
            if value:
                # Domain lists should contain hostnames, not full URLs.
                if "://" in value or "/" in value:
                    raise ValueError(f"Expected hostname, not URL: {value!r}")
                domains.append(value.rstrip("."))
    if not domains:
        raise ValueError(f"No domains found in {path}")
    return domains

################################################################################
# DNS Query Time Tests Section
################################################################################

def dns_exchange(query, protocol, timeout, dnssec_enabled, dns_resolver):
    if dns_resolver.lower() == "cloudflare":
        resolver_ip = CLOUDFLARE_RESOLVER_IP
        dot_host = CLOUDFLARE_DOT_HOST
        doh_url = CLOUDFLARE_DOH_URL
    elif dns_resolver.lower() == "google":
        resolver_ip = GOOGLE_RESOLVER_IP
        dot_host = GOOGLE_DOT_HOST
        doh_url = GOOGLE_DOH_URL
    else:
        raise ValueError("dns_exchange currently supports Google and Cloudflare Servers")

    # Hold DO constant across treatments; CD controls upstream checking policy.
    query.use_edns(edns=0, ednsflags=query.ednsflags | dns.flags.DO, payload=1232)
    query.flags |= dns.flags.AD
    if dnssec_enabled:
        query.flags &= ~dns.flags.CD
    else:
        query.flags |= dns.flags.CD
    if protocol == "do53":
        return dns.query.udp_with_fallback(query, resolver_ip, timeout=timeout)[0]
    if protocol == "dot":
        return dns.query.tls(
            query, resolver_ip, port=853, server_hostname=dot_host,
            verify=True, timeout=timeout,
        )
    if protocol == "doh":
        return dns.query.https(
            query, doh_url, bootstrap_address=resolver_ip,
            timeout=timeout, post=True, verify=True,
        )
    raise ValueError(f"Unknown protocol: {protocol}")


def dns_trial(domain, protocol, trial, timeout, qtype, dnssec_enabled=True, dns_resolver="cloudflare"):
    record = dict(timestamp_utc=timestamp(), protocol=protocol, domain=domain,
                  trial=trial, qtype=qtype, latency_ms="", rcode="",
                  truncated="", answer_rrs="", error="")
    query = dns.message.make_query(domain, qtype)
    start = time.perf_counter_ns()
    try:
        response = dns_exchange(query, protocol, timeout, dnssec_enabled, dns_resolver)
        record["latency_ms"] = round((time.perf_counter_ns() - start) / 1e6, 3)
        record["rcode"] = dns.rcode.to_text(response.rcode())
        record["dnssec_policy"] = "upstream_check" if dnssec_enabled else "checking_disabled"
        record["ad"] = bool(response.flags & dns.flags.AD)
        record["cd"] = bool(response.flags & dns.flags.CD)
        record["response_bytes"] = len(response.to_wire())
        record["dns_success"] = response.rcode() == dns.rcode.NOERROR
        record["truncated"] = bool(response.flags & dns.flags.TC)
        record["answer_rrs"] = sum(len(rrset) for rrset in response.answer)
    except Exception as exc:
        # The error is part of the result: never silently discard failures.
        record["dns_success"] = False
        record["latency_ms"] = round((time.perf_counter_ns() - start) / 1e6, 3)
        record["error"] = f"{type(exc).__name__}: {exc}"
    return record


################################################################################
# Page Load Time Test Section
################################################################################

def firefox_options(protocol, dns_resolver, use_python_stub=False):
    from selenium.webdriver.firefox.options import Options

    if dns_resolver.lower() == "cloudflare":
        resolver_ip = CLOUDFLARE_RESOLVER_IP
        dot_host = CLOUDFLARE_DOT_HOST
        doh_url = CLOUDFLARE_DOH_URL
    elif dns_resolver.lower() == "google":
        resolver_ip = GOOGLE_RESOLVER_IP
        dot_host = GOOGLE_DOT_HOST
        doh_url = GOOGLE_DOH_URL
    else:
        raise ValueError("dns_exchange currently supports Google and Cloudflare Servers")

    
    options = Options()
    options.add_argument("-headless")
    options.page_load_strategy = "normal"

    # Keep browser-initiated speculative work down and use fresh profiles.
    options.set_preference("network.dns.disablePrefetch", True)
    options.set_preference("network.prefetch-next", False)
    options.set_preference("network.predictor.enabled", False)
    options.set_preference("browser.cache.disk.enable", False)
    options.set_preference("browser.cache.memory.enable", False)
    options.set_preference("network.proxy.type", 0)  # no HTTP/SOCKS proxy

    if protocol == "doh" and not use_python_stub:
        # Strict DoH: don't silently fall back to OS DNS for normal lookups.
        options.set_preference("network.trr.mode", 3)
        options.set_preference("network.trr.uri", doh_url)
        options.set_preference("network.trr.bootstrapAddress", resolver_ip)
    else:
        # With a Python stub, all 3 protocols go via OS -> localhost:53.
        # Without it, Do53 or DoT must be configured at the OS level.
        options.set_preference("network.trr.mode", 5)
    return options


NAV_JS = """
const n = performance.getEntriesByType('navigation')[0];
if (!n || n.loadEventEnd <= 0) return null;
return {
  load_ms: n.loadEventEnd - n.startTime,
  dom_content_loaded_ms: n.domContentLoadedEventEnd - n.startTime,
  ttfb_ms: n.responseStart - n.startTime,
  dns_ms: n.domainLookupEnd - n.domainLookupStart,
  connect_ms: n.connectEnd - n.connectStart,
  resource_count: performance.getEntriesByType('resource').length
};
"""


def page_trial(domain, protocol, trial, timeout, use_python_stub=False, dnssec_enabled = False, dns_resolver = "cloudflare"):
    from selenium import webdriver
    from selenium.webdriver.support.ui import WebDriverWait

    route = "python_stub" if use_python_stub else ("firefox_doh" if protocol == "doh" else "os_resolver")
    record = dict(timestamp_utc=timestamp(), protocol=protocol, dns_path=route,
                  domain=domain, trial=trial, final_url="", load_ms="",
                  dom_content_loaded_ms="", ttfb_ms="", dns_ms="",
                  connect_ms="", resource_count="", error="")
    driver = None
    try:
        # A new Firefox process/profile for EVERY trial avoids carryover of
        # browser DNS/HTTP/TLS caches, although upstream resolver caching remains.
        driver = webdriver.Firefox(options=firefox_options(protocol, dns_resolver, use_python_stub))
        driver.set_page_load_timeout(timeout)
        driver.get(f"https://{domain}/")
        record["final_url"] = driver.current_url
        data = WebDriverWait(driver, 5).until(
            lambda d: d.execute_script(NAV_JS)
        )
        for key, value in data.items():
            record[key] = round(value, 3) if isinstance(value, float) else value
    except Exception as exc:
        record["error"] = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        if driver is not None:
            driver.quit()
    return record


# A lightweight loopback DNS stub lets Firefox's *native OS DNS path* use
# any of the three upstream protocols without an external DoT/DoH daemon.
# It deliberately does not implement a cache and currently opens fresh upstream
# connections per query. Research implications are discussed in the answer.
class _DNSStubMixin:
    def forward(self, payload, dnssec_enabled, dns_resolver):
        if dns_resolver.lower() == "cloudflare":
            resolver_ip = CLOUDFLARE_RESOLVER_IP
            dot_host = CLOUDFLARE_DOT_HOST
            doh_url = CLOUDFLARE_DOH_URL
        elif dns_resolver.lower() == "google":
            resolver_ip = GOOGLE_RESOLVER_IP
            dot_host = GOOGLE_DOT_HOST
            doh_url = GOOGLE_DOH_URL
        else:
            raise ValueError("dns_exchange currently supports Google and Cloudflare Servers")

        try:
            query = dns.message.from_wire(payload)
        except Exception:
            return None
        domain = query.question[0].name.to_text() if query.question else ""
        qtype = dns.rdatatype.to_text(query.question[0].rdtype) if query.question else ""
        start = time.perf_counter_ns()
        error = ""
        try:
            answer = dns_exchange(query, self.server.protocol, self.server.upstream_timeout, dnssec_enabled, dns_resolver)
            if self.server.protocol == "do53" and (answer.flags & dns.flags.TC):
                # Do53 allows TCP fallback when UDP responses are truncated.
                answer = dns.query.tcp(query, resolver_ip,
                                       timeout=self.server.upstream_timeout)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            print(f"Local stub forwarding error: {error}", file=sys.stderr)
            answer = dns.message.make_response(query)
            answer.set_rcode(dns.rcode.SERVFAIL)
        self.server.log_query(
            dict(timestamp_utc=timestamp(), protocol=self.server.protocol,
                 domain=domain, qtype=qtype,
                 latency_ms=round((time.perf_counter_ns() - start) / 1e6, 3),
                 rcode=dns.rcode.to_text(answer.rcode()), error=error)
        )
        return answer.to_wire()


class _UDPHandler(_DNSStubMixin, socketserver.BaseRequestHandler):
    def handle(self, dnssec_enabled, dns_resolver):
        packet, udp_socket = self.request
        reply = self.forward(packet, dnssec_enabled, dns_resolver)
        if reply is not None:
            udp_socket.sendto(reply, self.client_address)


class _TCPHandler(_DNSStubMixin, socketserver.BaseRequestHandler):
    def handle(self, dnssec_enabled, dns_resolver):
        while True:
            header = self._read_exact(2)
            if header is None:
                return
            size = int.from_bytes(header, "big")
            if size == 0:
                return
            packet = self._read_exact(size)
            if packet is None:
                return
            reply = self.forward(packet, dnssec_enabled, dns_resolver)
            if reply is not None:
                self.request.sendall(len(reply).to_bytes(2, "big") + reply)

    def _read_exact(self, size):
        data = bytearray()
        while len(data) < size:
            chunk = self.request.recv(size - len(data))
            if not chunk:
                return None
            data.extend(chunk)
        return bytes(data)


class _ThreadedUDPServer(socketserver.ThreadingMixIn, socketserver.UDPServer):
    allow_reuse_address = True
    daemon_threads = True


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class LocalDNSStub:
    def __init__(self, protocol, timeout, output=None, port=53):
        self.servers = []
        self.started = False
        self.file = None
        self.lock = threading.Lock()
        if output is not None:
            self.file = output.open("w", newline="", encoding="utf-8")
            self.writer = csv.DictWriter(self.file, fieldnames=STUB_COLUMNS)
            self.writer.writeheader()
        try:
            for server_class, handler in ((_ThreadedUDPServer, _UDPHandler),
                                          (_ThreadedTCPServer, _TCPHandler)):
                server = server_class(("127.0.0.1", port), handler)
                server.protocol = protocol
                server.upstream_timeout = timeout
                server.log_query = self.log_query
                self.servers.append(server)
        except Exception:
            self.close()
            raise

    def log_query(self, record):
        if self.file is not None:
            with self.lock:
                self.writer.writerow(record)
                self.file.flush()

    def start(self):
        self.started = True
        for server in self.servers:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

    def close(self):
        for server in self.servers:
            if self.started:
                server.shutdown()
            server.server_close()
        self.servers.clear()
        if self.file is not None:
            self.file.close()
            self.file = None



def run():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=("dns", "page", "stub"))
    parser.add_argument("--domains", type=Path)
    parser.add_argument("--protocol", required=True, choices=("do53", "dot", "doh"))
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--timeout", type=float, default=15)
    parser.add_argument("--qtype", choices=("A", "AAAA", "HTTPS"), default="A")
    parser.add_argument("--seed", type=int, default=1234)
    parser.add_argument("--use-python-stub", action="store_true",
                        help="Firefox OS DNS must point to a separately running Python stub (page mode)")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--dns-stub-port", type=int, default=53)
    args = parser.parse_args()
    if args.use_python_stub and args.mode != "page":
        parser.error("--use-python-stub is only available with 'page' mode")
    if args.mode != "stub" and args.domains is None:
        parser.error("--domains is required in dns/page modes")
    if args.repeats < 1 or args.timeout <= 0:
        parser.error("--repeats must be >= 1 and --timeout must be positive")

    if args.mode == "stub":
        print(f"Starting Python DNS stub on 127.0.0.1:{args.dns_stub_port} (UDP + TCP).", flush=True)
        print("OS resolver addresses:", dns.resolver.Resolver().nameservers, flush=True)
        print("Use Ctrl+C to stop the DNS server.", flush=True)
        stub = LocalDNSStub(args.protocol, args.timeout, args.output, args.dns_stub_port)
        try:
            stub.start()
            threading.Event().wait()
        except KeyboardInterrupt:
            print("\nClosing Python DNS stub. Goodbye...")
            pass
        finally:
            stub.close()
        return

    domains = domains_from_file(args.domains)
    out = args.output or Path(f"{args.mode}_{args.protocol}.csv")
    columns = DNS_COLUMNS if args.mode == "dns" else PAGE_COLUMNS
    rng = random.Random(args.seed)

    if args.mode == "page" and not args.use_python_stub and args.protocol in ("do53", "dot"):
        print(f"NOTE: Firefox will use your OS DNS for {args.protocol}; "
              "you must configure and verify that OS transport yourself.")

    write_results(args, out, columns, domains, rng)
    print(f"Results written to {out}")


def write_results(args, out, columns, domains, rng):
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for trial in range(1, args.repeats + 1):
            order = domains[:]
            rng.shuffle(order)
            for domain in order:
                if args.mode == "dns":
                    result = dns_trial(domain, args.protocol, trial, args.timeout, args.qtype)
                else:
                    result = page_trial(domain, args.protocol, trial,
                                        args.timeout, args.use_python_stub)
                writer.writerow(result)
                f.flush()
                print(f"{args.mode:4} {args.protocol:4} {domain:30} trial={trial} "
                      f"time={result.get('latency_ms', result.get('load_ms'))} "
                      f"error={result['error'][:80]}")


if __name__ == "__main__":
    run()
