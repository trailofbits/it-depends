import logging
import random
import string
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import Mock, patch

import pytest

from it_depends import audit
from it_depends.cache import PackageRepository
from it_depends.dependencies import InMemoryPackageCache, Package, Vulnerability
from it_depends.reporting import Event, Progress, reporting_session

logger = logging.getLogger(__name__)


def test_interrupt_cancels_audit_requests_that_have_not_started() -> None:
    packages = PackageRepository()
    packages.extend(Package("example", f"1.0.{index}", "pip") for index in range(6))
    requests: list[Package] = []
    started = threading.Event()
    release = threading.Event()

    class AuditExecutor(ThreadPoolExecutor):
        def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:  # noqa: FBT001, FBT002 - Match the executor interface.
            super().shutdown(wait=False, cancel_futures=cancel_futures)
            release.set()
            super().shutdown(wait=wait)

    def query(package: Package) -> tuple[Vulnerability, ...]:
        requests.append(package)
        started.set()
        assert release.wait(timeout=5)
        return ()

    def interrupt(event: Event) -> None:
        if isinstance(event, Progress) and event.total == len(packages) and not event.finished:
            assert started.wait(timeout=5)
            raise KeyboardInterrupt

    with (
        patch.object(audit, "ThreadPoolExecutor", AuditExecutor),
        patch.object(audit.OSVProject, "query", side_effect=query),
        reporting_session(interrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        audit.vulnerabilities(packages, nworkers=1)
    assert len(requests) == 1


def _rand_str(n: int) -> str:
    """Returns a random string of length n (upper, lower and digits)"""
    return "".join(random.choice(string.ascii_lowercase + string.ascii_uppercase + string.digits) for i in range(n))  # noqa: S311


def _version_str() -> str:
    """Returns a typical version string (x.y.z)"""
    return f"{random.randint(0, 30)}.{random.randint(0, 5)}.{random.randint(0, 9)}"  # noqa: S311


def _random_package() -> Package:
    """Returns a package of random name, version and source"""
    return Package(_rand_str(10), _version_str(), _rand_str(5))


def _random_packages(num_packages: int) -> InMemoryPackageCache:
    """Returns PackacgeCache populated with num_package random Packages"""
    packages = InMemoryPackageCache()
    list(map(packages.add, [_random_package() for i in range(num_packages)]))
    return packages


def _random_vulnerability() -> Vulnerability:
    """Create a random vulnerability"""
    return Vulnerability(
        _rand_str(10),
        [_rand_str(3) for _ in range(random.randint(0, 7)) if random.randint(0, 100) < 90],  # noqa: PLR2004, S311
        _rand_str(random.randint(0, 10)),  # noqa: S311
    )


def _random_vulnerabilities(max_count: int) -> list[Vulnerability]:
    """Return up to max_count vulnerabilities"""
    return [_random_vulnerability() for _ in range(random.randint(0, max_count))]  # noqa: S311


class TestAudit(TestCase):
    def setUp(self) -> None:
        # To be able to repeat a failing test the seed for random is logged
        seed = int(time.time())
        random.seed(seed)
        logger.warning("Using seed: %s", seed)

    @patch("it_depends.audit.post")
    def test_nopackages_no_requests(self, mock_post: Mock) -> None:
        packages = _random_packages(0)
        ret = audit.vulnerabilities(packages)
        assert ret == packages
        mock_post.assert_not_called()

    @patch("it_depends.audit.post")
    def test_valid_limited_info_response(self, mock_post: Mock) -> None:
        """Ensures that a single vuln with the minimum amount of info we require works"""
        packages = _random_packages(1)
        mock_post().json.return_value = {"vulns": [{"id": "123"}]}
        ret = audit.vulnerabilities(packages)

        pkg = next(p for p in ret)
        vuln = next(v for v in pkg.vulnerabilities)  # Assume one vulnerability
        assert vuln.id == "123"
        assert len(vuln.aliases) == 0
        assert vuln.summary == "N/A"

    @patch("it_depends.audit.post")
    def test_no_vulns_can_be_handled(self, mock_post: Mock) -> None:
        """No vulnerability info can still be handled"""
        packages = _random_packages(1)
        mock_post().json.return_value = {}
        ret = audit.vulnerabilities(packages)
        assert all(len(p.vulnerabilities) == 0 for p in ret)

    @patch("it_depends.audit.post")
    def test_handles_ten_thousand_requests(self, mock_post: Mock) -> None:
        """Constructs ten thousand random packages and maps random vulnerabilities to the packages.
        Ensures that the vulnerability information received from OSV is reflected in the Packages"""

        # Create 10k random packages (name, version, source)
        packages = _random_packages(10000)

        # For each of the packages map 0 or more vulnerabilities
        package_vuln = {(pkg.name, str(pkg.version)): _random_vulnerabilities(10) for pkg in packages}

        # Mocks the json-request to OSV, returns whatever info is in the package_vuln-map
        def _osv_response(_, json: dict, **kwargs: object) -> Mock:  # noqa: ANN001, ARG001
            m = Mock()
            key = (json["package"]["name"], json["version"])
            if key in package_vuln:
                m.json.return_value = {"vulns": [x.to_obj() for x in package_vuln[key]]}
            else:
                m.json.return_value = {}
            m.raise_for_status = Mock()
            return m

        mock_post.side_effect = _osv_response

        # Query all packages for vulnerabilities, ensure that each package received vulnerabilitiy
        # info as stated in the package_vuln-map created earlier.
        for pkg in audit.vulnerabilities(packages):
            pkgvuln = sorted(pkg.vulnerabilities)
            expectedvuln = sorted(package_vuln[(pkg.name, str(pkg.version))])

            assert pkgvuln == expectedvuln

    @patch("it_depends.audit.post")
    def test_exceptions_are_logged_and_isolated(self, mock_post: Mock) -> None:
        """Ensure that if exceptions happen during vulnerability querying they do not kill execution.
        They shall still be logged."""
        packages = _random_packages(100)
        lock = threading.Lock()
        counter = 0

        def _osv_response(_, json: dict, **kwargs: object) -> Mock:  # noqa: ANN001, ARG001
            nonlocal counter
            m = Mock()
            m.json.return_value = {}
            m.raise_for_status = Mock()
            with lock:
                counter += 1
                if counter % 2 == 0:
                    msg = "Ouch."
                    raise Exception(msg)  # noqa: TRY002
            return m

        mock_post.side_effect = _osv_response

        assert len(audit.vulnerabilities(packages)) == 100  # noqa: PLR2004
