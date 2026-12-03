"""
Tests for Master Console consolidation and Workspace Switchers.
Verifies that:
1. /hub/ serves the consolidated master console with all 3 views (#viewGateway, #viewReview, #viewLifecycle).
2. /hub/ includes the top-left workspace switcher pointing to sdoc_enterprise.db and linking to /desk/.
3. /desk/ serves the dedicated OAuth desk with the workspace switcher pointing to sdoc_oauth.db and linking to /hub/.
4. /ui/gateway.html and /ui/shipments.html redirect to #gateway and #lifecycle respectively.
5. Static JS assets /hub/js/gateway.js and /hub/js/lifecycle.js are served properly.
6. The root path opens the hub; old /ui and /shipmail paths redirect to the new ones.
"""

from fastapi.testclient import TestClient
from app.main import app

client = TestClient(app)


def test_master_console_page():
    res = client.get("/hub/")
    assert res.status_code == 200
    html = res.text

    # Top-left Workspace switcher exists
    assert "ws-switcher" in html
    assert "wsTrigger" in html
    assert "wsDropdown" in html
    assert "sdoc_enterprise.db" in html
    assert "/desk/" in html

    # All 3 views exist in single page
    assert 'id="viewGateway"' in html
    assert 'id="viewReview"' in html
    assert 'id="viewLifecycle"' in html

    # Workflow navigation buttons exist
    assert 'id="navGateway"' in html
    assert 'id="navReview"' in html
    assert 'id="navLifecycle"' in html

    # Scripts are loaded
    assert "/hub/js/gateway.js" in html
    assert "/hub/js/lifecycle.js" in html
    assert "switchView" in html


def test_shipmail_desk_workspace_switcher():
    res = client.get("/desk/")
    assert res.status_code == 200
    html = res.text

    # Workspace switcher exists
    assert "ws-switcher" in html
    assert "wsTrigger" in html
    assert "wsDropdown" in html
    assert "sdoc_oauth.db" in html
    assert "/hub/" in html

    # Simulated demo rows should be gone
    assert "simRow" not in html


def test_gateway_and_shipments_redirects():
    """The retired page URLs are still bookmarked, so they redirect server-side.
    A JS stub would boot the retired markup and its poller before navigating."""
    res_gw = client.get("/ui/gateway.html", follow_redirects=False)
    assert res_gw.status_code == 302
    assert res_gw.headers["location"] == "/hub/#gateway"

    res_ship = client.get("/ui/shipments.html", follow_redirects=False)
    assert res_ship.status_code == 302
    assert res_ship.headers["location"] == "/hub/#lifecycle"

    # Following the redirect lands on the merged console, not on a stub page
    follow = client.get("/ui/gateway.html")
    assert follow.status_code == 200
    assert 'id="viewGateway"' in follow.text
    assert 'id="viewLifecycle"' in follow.text


def test_static_js_modules():
    res_gw_js = client.get("/hub/js/gateway.js")
    assert res_gw_js.status_code == 200
    assert "window.Gateway" in res_gw_js.text

    res_lc_js = client.get("/hub/js/lifecycle.js")
    assert res_lc_js.status_code == 200
    assert "window.Lifecycle" in res_lc_js.text
    # The module must be pure JS. It used to open with a retired page fragment,
    # whose bare `</script>` made the whole file a SyntaxError.
    assert "</script>" not in res_lc_js.text
    assert "<style" not in res_lc_js.text
    assert 'getElementById("view")' not in res_lc_js.text


def test_old_workspace_paths_redirect():
    """Old /ui and /shipmail bookmarks, emails and README links keep working."""
    for old, new in [
        ("/ui", "/hub/"),
        ("/ui/", "/hub/"),
        ("/ui/js/gateway.js", "/hub/js/gateway.js"),
        ("/shipmail", "/desk/"),
        ("/shipmail/", "/desk/"),
    ]:
        res = client.get(old, follow_redirects=False)
        assert res.status_code == 302, old
        assert res.headers["location"] == new, old


def test_legacy_redirects_preserve_query_string():
    """Old email links carry search/view parameters; keep them on redirect."""
    for old, new in [
        ("/ui/?search=ABC123", "/hub/?search=ABC123"),
        ("/ui/js/gateway.js?v=2", "/hub/js/gateway.js?v=2"),
        ("/ui/gateway.html?search=ABC", "/hub/?search=ABC#gateway"),
        ("/shipmail/?view=shipments", "/desk/?view=shipments"),
        ("/shipmail/data/emails.json?x=1", "/desk/data/emails.json?x=1"),
    ]:
        res = client.get(old, follow_redirects=False)
        assert res.status_code == 302, old
        assert res.headers["location"] == new, old


def test_root_opens_hub():
    res = client.get("/", follow_redirects=False)
    assert res.status_code in (302, 307)
    assert res.headers["location"] == "/hub/"

    follow = client.get("/")
    assert follow.status_code == 200
    assert 'id="viewGateway"' in follow.text
