from datetime import datetime, timezone
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import requests

from sources import fetch_appstore, fetch_hn, fetch_youtube


def response(data):
    return Mock(status_code=200, **{"json.return_value": data})


def written_review(date="2026-05-07T12:00:00Z"):
    return {
        "id": {"label": "sample-review"},
        "im:rating": {"label": "4"},
        "title": {"label": "Feedback"},
        "content": {"label": "The app made it easy to send feedback after the demonstration."},
        "updated": {"label": date},
    }


def test_app_store_link_bypasses_search_and_explains_reviews_outside_window():
    link = "https://apps.apple.com/ca/app/mycutcorep/id1578748367?platform=ipad"

    def get(url, **kwargs):
        assert urlsplit(url).path.startswith("/ca/rss/customerreviews/")
        entries = [written_review()] if "page=1/" in url else []
        return response({"feed": {"entry": entries}})

    with patch("sources.requests.get", side_effect=get):
        recent, note = fetch_appstore("Vector Marketing Corporation", datetime(2026, 6, 2, tzinfo=timezone.utc),
                                      app_url=link)
        all_time, all_time_note = fetch_appstore("Vector Marketing Corporation", app_url=link)
    assert recent == []
    assert note == "App Store: no reviews in this date range. Try All time."
    assert all_time_note == ""
    assert [item["date"] for item in all_time] == ["2026-05-07"]
    assert all_time[0]["url"] == "https://apps.apple.com/ca/app/id1578748367"


def test_app_store_finds_tesla_and_reads_past_empty_or_failed_pages():
    def get(url, **kwargs):
        if url.endswith("/search"):
            assert kwargs["params"]["term"] == "Tesla"
            return response({"results": [
                {"trackName": "Tesla Service Guide", "sellerName": "Other", "trackId": 2},
                {"trackName": "Tesla", "sellerName": "Tesla Inc", "trackId": 582007913},
            ]})
        assert "/id=582007913/" in url
        if "page=1/" in url:
            raise requests.Timeout()
        entries = [written_review()] if "page=5/" in url or "page=6/" in url else []
        return response({"feed": {"entry": entries}})

    with patch("sources.requests.get", side_effect=get):
        items, note = fetch_appstore("Tesla, Inc.")
    assert len(items) == 1
    assert items[0]["source"] == "App Store"
    assert "Some review pages were unavailable." in note


def test_app_store_distinguishes_empty_feed_from_an_unreachable_feed():
    link = "https://apps.apple.com/us/app/mycutcorep/id1578748367"
    with patch("sources.requests.get", return_value=response({"feed": {"entry": [{"id": {"label": "app"}}]}})):
        items, empty_note = fetch_appstore("MyCutcoRep", app_url=link)
    assert items == [] and "returned no written reviews" in empty_note

    with patch("sources.requests.get", side_effect=requests.ConnectionError()):
        items, unavailable_note = fetch_appstore("MyCutcoRep", app_url=link)
    assert items == [] and "could not be reached" in unavailable_note


def test_hacker_news_matches_common_brand_names_and_related_story_titles():
    hits = [
        {"objectID": "1", "comment_text": "I use the Tesla app to check charging progress, especially when I am away from home."},
        {"objectID": "2", "story_title": "Tesla releases an app update",
         "comment_text": "The new interface takes longer to load for me than the previous version on the same device."},
        {"objectID": "3", "comment_text": "The Teslawatch service is a different product and I pay for its annual software plan."},
    ]
    with patch("sources.requests.get", return_value=response({"hits": hits})) as get:
        items = fetch_hn("Tesla, Inc.")
    assert get.call_args.kwargs["params"]["query"] == "Tesla"
    assert [item["url"].rsplit("=", 1)[-1] for item in items] == ["1", "2"]
    assert items[1]["context"] == "Tesla releases an app update"


def test_youtube_omits_unrelated_homesteading_comments():
    def thread(comment_id, body):
        return {"snippet": {"topLevelComment": {"id": comment_id, "snippet": {"textDisplay": body}}}}

    with patch("sources.requests.get", side_effect=[
        response({"items": [{"id": {"videoId": "homestead"}, "snippet": {"title": "Winter on the homestead"}},
                            {"id": {"videoId": "app-review"}, "snippet": {"title": "MyCutcoRep app overview"}}]}),
        response({"items": [thread("off-topic", "I enjoyed watching your garden update and the latest homesteading tips.")]}),
        response({"items": [thread("on-topic", "The feedback form takes about a minute and works well on my phone.")]}),
    ]):
        items = fetch_youtube("MyCutcoRep", "test-key")
    assert [item["url"] for item in items] == ["https://www.youtube.com/watch?v=app-review&lc=on-topic"]
