"""Test the fact dictionary API view."""

import pytest
from rest_framework.reverse import reverse

from api.fact_dictionary import view as fact_dictionary_view
from quipucords.release import infer_version


@pytest.mark.django_db
class TestFactDictionary:
    """Tests the fact dictionary view."""

    def test_serves_the_bundled_document(self, client_logged_in):
        """The endpoint returns the fact dictionary shipped with this build."""
        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url)

        assert response.status_code == 200
        assert response.headers["Content-Type"] == "text/markdown; charset=utf-8"
        assert response.text.startswith(
            "# Red Hat Asset Discovery Facts Data Dictionary"
        )

    def test_reports_the_running_version(self, client_logged_in):
        """The served document and filename identify the running release."""
        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url)

        version = infer_version()
        assert f"version: **{version}**" in response.text
        assert (
            f'filename="fact-dictionary-{version}.md"'
            in (response.headers["Content-Disposition"])
        )

    def test_requires_authentication(self, client_logged_out):
        """The endpoint is not public."""
        url = reverse("v2:fact-dictionary")
        response = client_logged_out.get(url)
        assert response.status_code in (401, 403)

    def test_missing_document_returns_404(self, client_logged_in, mocker, tmp_path):
        """A build without the bundled document reports 404, not a crash."""
        mocker.patch.object(
            fact_dictionary_view,
            "FACT_DICTIONARY_PATH",
            tmp_path / "absent.md",
        )
        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url)
        assert response.status_code == 404
        # The 404 has to tell a developer running from source how to fix it.
        assert "make generate-fact-dictionary" in response.json()["detail"]

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_read_only(self, client_logged_in, method):
        """Only GET is allowed."""
        url = reverse("v2:fact-dictionary")
        response = getattr(client_logged_in, method)(url)
        assert response.status_code == 405
