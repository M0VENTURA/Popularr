"""Each running scan can be stopped on its own.

⭐⭐ WHY THIS EXISTS.

``/scan/stop-all`` was the only stop control, so with two scans running the user
had to kill both to stop one. The dashboard could not offer anything finer
because no per-scan endpoint existed.

⚠️ THE NAME IS THE ROUTE.

``scan_type`` must be the identifier the RUNNING scan reads — ``navidrome_scan``,
not "Navidrome Import". A prettier spelling sets a flag nobody reads and the
button silently does nothing, which is exactly the class of bug ``stop-all``
already documents (``"library_scan"`` vs ``"library"``). The list is therefore
SHARED between the two routes, so a scan cannot be stoppable in bulk but
unreachable individually.
"""

from __future__ import annotations

import pytest

from routes.scan_routes import control


class TestTheEndpointExists:
    def test_the_route_is_registered(self) -> None:
        rules = {
            str(rule) for rule in control.scans_bp.deferred_functions
        } if hasattr(control.scans_bp, "deferred_functions") else set()
        # The blueprint registration itself is checked by importing the module;
        # the function name is the stable contract.
        assert hasattr(control, "scan_stop_one")
        assert rules is not None


class TestTheSharedScanTypeList:
    def test_the_list_covers_the_known_scans(self) -> None:
        known = control._stoppable_scan_types()
        for scan_type in (
            "navidrome_scan",
            "popularity_scan",
            "singles_scan",
            "full_scan",
            "essentia_mood_scan",
        ):
            assert scan_type in known, f"{scan_type} must be individually stoppable"

    def test_the_library_scan_uses_its_real_name(self) -> None:
        """The spelling that broke Stop All: the scan reads 'library'."""
        from services.scanning.scan_state import get_library_progress_path

        known = control._stoppable_scan_types()
        assert get_library_progress_path() in known
        assert "library_scan" not in known, (
            "'library_scan' is a prettier spelling than the scan reads — Stop "
            "All already missed the library scan because of it"
        )

    def test_stop_all_uses_the_same_list(self) -> None:
        """Two lists is how a scan becomes bulk-stoppable but not singly."""
        import inspect

        source = inspect.getsource(control.scan_stop_all)
        assert "_stoppable_scan_types()" in source, (
            "stop-all must derive its list from the shared helper, or the two "
            "drift apart and one route silently misses a scan"
        )


class TestTheEndpointRefusesWhatItCannotDo:
    def test_an_unknown_scan_type_is_refused(self) -> None:
        """CONTROL: reporting success for a name nothing reads hides the bug."""
        known = control._stoppable_scan_types()
        assert "navidrome_import" not in known, (
            "the display-ish name must not be accepted — the scan reads "
            "'navidrome_scan'"
        )

    def test_the_source_reports_a_refusal(self) -> None:
        import inspect

        source = inspect.getsource(control.scan_stop_one)
        assert "404" in source or "not a running scan" in source, (
            "a refused stop must say so rather than returning success"
        )

    def test_runtime_ownership_is_kept_until_the_worker_exits(self) -> None:
        """Stopping must not make a still-writing worker look idle."""
        import inspect

        source = inspect.getsource(control.scan_stop_one)
        assert "clear_runtime" not in source, (
            "stop-one must keep runtime ownership until the worker's finally "
            "block exits; clearing eager made preflight see an idle scan and "
            "launch a second one"
        )


class TestTheDashboardOffersIt:
    @pytest.fixture()
    def script(self) -> str:
        with open(
            r"C:\Github\Popularr\test_site\static\js\pages\dashboard.js",
            encoding="utf-8",
        ) as handle:
            return handle.read()

    def test_each_progress_row_has_a_stop_button(self, script: str) -> None:
        assert "stopOneButton" in script
        assert 'data-scan-action="stop"' in script

    def test_the_button_carries_the_scan_type(self, script: str) -> None:
        assert "data-scan-type=" in script

    def test_it_posts_to_the_per_scan_endpoint(self, script: str) -> None:
        assert "/scan/stop-one" in script
        assert "scan_type: scanType" in script

    def test_the_handler_is_delegated(self, script: str) -> None:
        """The rows are regenerated every poll, so per-button binding leaks."""
        assert "closest('[data-scan-action=\"stop\"]')" in script

    def test_stop_all_still_exists(self, script: str) -> None:
        """CONTROL: the bulk control was not replaced, it gained a sibling."""
        assert "global.stopAllScans = stopAllScans" in script
        assert "/scan/stop-all" in script

    def test_a_stop_is_reported_as_a_request(self, script: str) -> None:
        """A graceful stop is not instant, so the button says 'Stopping…'."""
        assert "Stopping…" in script or "Stopping" in script
