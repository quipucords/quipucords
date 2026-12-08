"""Test the fact dictionary API view."""

import pytest
from django.conf import settings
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
        assert response.headers["Content-Type"] == "application/json"

        payload = response.json()
        assert payload["version"] == infer_version()
        assert payload["sources"]["network"]["cpu_count"]["role"] == "cpu"

    @pytest.mark.parametrize("accept", ["*/*", "application/json", "text/html", ""])
    def test_defaults_to_json(self, client_logged_in, accept):
        """Anything that is not an explicit Markdown request gets JSON."""
        url = reverse("v2:fact-dictionary")
        headers = {"accept": accept} if accept else {}
        response = client_logged_in.get(url, headers=headers)

        assert response.status_code == 200
        assert response.headers["Content-Type"] == "application/json"
        assert set(response.json()) == {"version", "sources"}

    def test_serves_markdown_when_requested(self, client_logged_in):
        """Accept: text/markdown returns the rendered document."""
        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url, headers={"accept": "text/markdown"})

        assert response.status_code == 200
        assert response.headers["Content-Type"] == "text/markdown; charset=utf-8"
        assert response.text.startswith(
            f"# {settings.QUIPUCORDS_PRODUCT_NAME} Facts Data Dictionary"
        )

    @pytest.mark.parametrize(
        "accept,suffix",
        [("application/json", ".json"), ("text/markdown", ".md")],
    )
    def test_filename_matches_the_variant(self, client_logged_in, accept, suffix):
        """The download filename reflects the format actually served."""
        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url, headers={"accept": accept})

        expected = f'filename="fact-dictionary-{infer_version()}{suffix}"'
        assert expected in response.headers["Content-Disposition"]

    @pytest.mark.parametrize(
        "accept,suffix",
        [("application/json", ".json"), ("text/markdown", ".md")],
    )
    def test_served_bytes_match_the_checked_in_file(
        self, client_logged_in, accept, suffix
    ):
        """What the API serves is byte-identical to the file at the tag."""
        from api.fact_dictionary.view import DOCS_DIR

        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url, headers={"accept": accept})
        on_disk = (DOCS_DIR / f"fact-dictionary{suffix}").read_text()
        assert response.text == on_disk

    def test_reports_the_running_version(self, client_logged_in):
        """The served document and filename identify the running release."""
        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url, headers={"accept": "text/markdown"})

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

    @pytest.mark.parametrize(
        "accept,media_type",
        [
            ("text/markdown", fact_dictionary_view.MARKDOWN_MEDIA_TYPE),
            ("application/json", fact_dictionary_view.JSON_MEDIA_TYPE),
        ],
    )
    def test_missing_document_returns_404(
        self, client_logged_in, mocker, tmp_path, accept, media_type
    ):
        """A build without a bundled document reports 404, not a crash."""
        variants = dict(fact_dictionary_view.VARIANTS)
        variants[media_type] = (tmp_path / "absent", variants[media_type][1])
        mocker.patch.object(fact_dictionary_view, "VARIANTS", variants)

        url = reverse("v2:fact-dictionary")
        response = client_logged_in.get(url, headers={"accept": accept})
        assert response.status_code == 404
        # The 404 has to tell a developer running from source how to fix it,
        # whichever format they asked for.
        assert "make generate-fact-dictionary" in response.content.decode()

    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_read_only(self, client_logged_in, method):
        """Only GET is allowed."""
        url = reverse("v2:fact-dictionary")
        response = getattr(client_logged_in, method)(url)
        assert response.status_code == 405
