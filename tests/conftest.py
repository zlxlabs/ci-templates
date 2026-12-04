"""Install the rendered-model stand-in before any release test builds its docker mock.

Importing the fixture module rebinds ``_rendered_model_fixture`` on the shared
reconcile helper, so every stand-in answers ``config --format json``.
"""
import test_release_reconcile_stale  # noqa: F401
