"""Render the navigation to check grouping, ingress-safe links and current-page state."""
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from app.web import create_app
from test_sync import syncer


class Navigation(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_nav = False
        self.in_system = False
        self.links = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "nav" and attrs.get("aria-label") == "Main navigation":
            self.in_nav = True
        elif self.in_nav and tag == "details":
            self.in_system = True
        elif self.in_nav and tag == "a":
            self.current = {"href": attrs["href"], "nested": self.in_system,
                            "current": attrs.get("aria-current"), "text": ""}

    def handle_data(self, data):
        if self.current is not None:
            self.current["text"] += data

    def handle_endtag(self, tag):
        if tag == "a" and self.current is not None:
            self.links.append(self.current)
            self.current = None
        elif tag == "details":
            self.in_system = False
        elif tag == "nav":
            self.in_nav = False


@pytest.mark.parametrize("path,href", [
    ("/", "."), ("/properties", "properties"), ("/staff", "staff"),
    ("/setup?section=locks", "setup?section=locks"), ("/events", "events"),
    ("/extension-preview?owner=Mike", "extension-preview?owner=Mike"),
    ("/turnover-rules?owner=Kurt", "turnover-rules?owner=Kurt"),
])
def test_navigation_groups_work_and_marks_the_current_page(syncer, path, href):
    html = TestClient(create_app(syncer)).get(path).text
    nav = Navigation()
    nav.feed(html)
    assert [link["text"] for link in nav.links if not link["nested"]] == ["Today", "Properties", "Market Search"]
    assert [link["href"] for link in nav.links if link["current"] == "page"] == [href]
    labels = [link["text"] for link in nav.links]
    assert labels.count("Who’s extending?") == labels.count("Turnover rules") == 1
    assert labels.count("Owner & Stripe settings") == 1
    assert "Ask Stay Automation" not in labels
    assert 'class="header-help"' in html
    assert "Guest Journey Log" in labels
    for menu in ("Bookings", "Tools", "Settings"):
        assert f"<summary>{menu}</summary>" in html
    if path == "/setup?section=locks":
        assert 'action="settings-save"' in html
        assert 'action="thermostat-settings-save"' not in html
        assert 'action="smtp-settings-save"' not in html


@pytest.mark.parametrize("question,answer,href", [
    ("Where can I adjust the minimum required days of a QR code stay?",
     "Minimum nights for a QR extension", "staff-signin/owner"),
    ("Where do I go to confirm my Stripe connections are live?",
     "Stripe connections and live payment setup", "staff-signin/owner"),
    ("Where can I change the door code for my cleaners?",
     "Cleaner and staff door codes", "staff?owner=Mike#staff-lock-codes"),
    ("I replaced a lock and need to pair the new lock",
     "Pair or replace a lock or thermostat", "properties#unassigned-devices"),
])
def test_navigation_questions_show_the_best_answer_with_owner_scope(syncer, question, answer, href):
    client = TestClient(create_app(syncer))
    today = client.get("/?owner=Mike")
    assert 'class="header-help" href="navigation-help?owner=Mike"' in today.text
    response = client.post("/navigation-help?owner=Mike", data={"question": question})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert 'class="header-help" href="navigation-help?owner=Mike" aria-current=page' in response.text
    first = response.text.split('class="help-result"', 1)[1].split("</article>", 1)[0]
    assert answer in first
    assert f'href="{href}"' in first


def test_unknown_navigation_question_shows_topic_index_and_escapes_input(syncer):
    response = TestClient(create_app(syncer)).post("/navigation-help", data={"question": "<script>unrelated</script>"})
    assert response.status_code == 200
    assert "No matching answer" in response.text
    assert "Browse topics" in response.text
    assert "<script>unrelated</script>" not in response.text


def test_extension_pricing_shows_only_selected_owners_applied_nights(syncer):
    for listing, owner, applied, tracking, rate in (
        (1101, "Kurt", 1, 1, "187.21"),
        (1102, "Mike", 1, 1, "188.22"),
        (1103, "Kurt", 0, 1, "189.23"),
        (1104, "Kurt", 1, 0, "190.24"),
    ):
        syncer.db.execute(
            "INSERT INTO extension_rates(listing_id,night,rate,owner,applied,tracking,verified_rate) "
            "VALUES (?,?,?,?,?,?,?)",
            (listing, "2099-12-07", rate, owner, applied, tracking, rate),
        )
    html = TestClient(create_app(syncer)).get("/extension-pricing?owner=Kurt").text
    assert "187.21" in html
    assert "188.22" not in html
    assert "189.23" not in html
    assert "190.24" not in html
    assert 'id="extension-pricing-preview-button"' in html
    assert 'href="extension-pricing-refresh"' not in html
