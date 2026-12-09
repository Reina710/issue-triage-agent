import socket
from pathlib import Path
import sys
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.request import Request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from github_transport import API_HOST, Addresses, history_open


class GitHubTransport(TestCase):
    def test_only_public_service_dns_is_substituted(self):
        dns = Addresses()

        def fallback():
            dns.ips = ["1.1.1.1"]
            return dns.ips

        open_socket = Mock(side_effect=[socket.gaierror(), object()])
        with patch.object(dns, "recover", side_effect=fallback) as resolver:
            dns.connect(open_socket, (API_HOST, 443), 4, None)
            resolver.assert_called_once()
        self.assertEqual(
            [call.args[0] for call in open_socket.call_args_list], [(API_HOST, 443), ("1.1.1.1", 443)]
        )
        with self.assertRaises(URLError):
            history_open()(Request("https://example.invalid/"), timeout=1)
