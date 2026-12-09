"""Recover GitHub API address lookup while retaining normal hostname-verified TLS."""

from http.client import HTTPSConnection
from ipaddress import IPv4Address
import json
import socket
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener, urlopen


API_HOST = "api.github.com"
RESOLVERS = ("https://dns.alidns.com/resolve", "https://dns.google/resolve")


class Addresses:
    def __init__(self):
        self.ips = []
        self.until = 0

    def recover(self):
        for base in RESOLVERS:
            req = Request(base + "?name=" + API_HOST + "&type=A", headers={"Accept": "application/dns-json"})
            try:
                with urlopen(req, timeout=6) as response:
                    result = json.load(response)
                choices = [
                    (IPv4Address(row["data"]), int(row["TTL"]))
                    for row in result.get("Answer", [])
                    if row["type"] == 1 and row["name"].rstrip(".").casefold() == API_HOST
                ]
                choices = [(str(ip), ttl) for ip, ttl in choices if ip.is_global]
                if choices and result.get("Status") == 0:
                    self.ips = [ip for ip, _ in choices]
                    self.until = monotonic() + min(300, max(5, min(ttl for _, ttl in choices)))
                    return self.ips
            except (OSError, ValueError, KeyError):
                continue
        raise socket.gaierror("GitHub API address lookup failed.")

    def connect(self, original, address, timeout, source):
        if address[0] != API_HOST:
            return original(address, timeout, source)
        if monotonic() >= self.until:
            try:
                return original(address, timeout, source)
            except socket.gaierror:
                self.recover()
        last = None
        for ip in self.ips:
            try:
                return original((ip, address[1]), timeout, source)
            except OSError as error:
                last = error
        self.until = 0
        raise last or socket.gaierror("No usable public GitHub API address.")


def history_open():
    addresses = Addresses()

    class Connection(HTTPSConnection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            original = self._create_connection
            self._create_connection = lambda address, timeout, source: addresses.connect(
                original, address, timeout, source
            )

    class HistoryTLS(HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Connection, req, context=self._context)

    class SameService(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if (urlsplit(newurl).scheme, urlsplit(newurl).netloc) != ("https", API_HOST):
                raise HTTPError(req.full_url, code, "Unexpected GitHub API redirect", headers, fp)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = build_opener(HistoryTLS(), SameService())

    def open_request(request, **kwargs):
        if (urlsplit(request.full_url).scheme, urlsplit(request.full_url).netloc) != ("https", API_HOST):
            raise URLError("The historical API client only contacts the registered HTTPS service.")
        return opener.open(request, **kwargs)

    return open_request
