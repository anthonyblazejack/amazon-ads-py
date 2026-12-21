from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest
import respx
from httpx import Request, Response

from amazon_ads import AmazonAds, ProfileClient
from amazon_ads.mcp.server import AdsTools
from amazon_ads.models import Profile
from amazon_ads.plans import ChangePlan, PlannedChange
from tests.conftest import NA, US_PROFILE

# Invented ids and keywords. Nothing here comes from a real account.
KEYWORD = {
    "keywordId": 101,
    "adGroupId": 202,
    "campaignId": 303,
    "keywordText": "mystery novels",
    "matchType": "phrase",
    "state": "enabled",
    "bid": 0.75,
}


def query(request: Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}


@pytest.fixture
def tools(ads: AmazonAds, tmp_path) -> AdsTools:  # type: ignore[no-untyped-def]
    ads._profiles = [Profile(profile_id=US_PROFILE, country_code="US", currency_code="USD")]
    return AdsTools(ads, plan_dir=tmp_path)


def test_keyword_list_pages_by_start_index_until_a_short_page(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    route = api.get(f"{NA}/sb/keywords").mock(
        side_effect=[
            Response(200, json=[{**KEYWORD, "keywordId": 1}, {**KEYWORD, "keywordId": 2}]),
            Response(200, json=[{**KEYWORD, "keywordId": 3}]),
        ]
    )
    found = us.sb.keywords.list(campaign_ids=[303], page_size=2)
    assert [k.keyword_id for k in found] == [1, 2, 3]
    first, second = (query(c.request) for c in route.calls)
    assert first["campaignIdFilter"] == "303"
    assert first["stateFilter"] == "enabled,paused"
    assert (first["startIndex"], second["startIndex"]) == ("0", "2")


def test_negative_keywords_ask_for_one_state_per_request(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    # The negative-keyword list takes a single state, so "every state" is two requests.
    route = api.get(f"{NA}/sb/negativeKeywords").mock(return_value=Response(200, json=[]))
    us.sb.negative_keywords.list(states=None)
    assert sorted(query(c.request)["stateFilter"] for c in route.calls) == ["archived", "enabled"]


def test_update_adds_the_parent_ids_amazon_requires(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    api.get(f"{NA}/sb/keywords").mock(return_value=Response(200, json=[KEYWORD]))
    put = api.put(f"{NA}/sb/keywords").mock(
        return_value=Response(207, json=[{"code": "SUCCESS", "keywordId": 101}])
    )
    result = us.sb.keywords.update([{"keywordId": "101", "bid": 0.95, "state": "PAUSED"}])
    assert result.ok
    assert json.loads(put.calls.last.request.content) == [
        {"keywordId": 101, "adGroupId": 202, "campaignId": 303, "bid": 0.95, "state": "paused"}
    ]


def test_update_reports_rejected_items_without_raising(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    api.get(f"{NA}/sb/keywords").mock(return_value=Response(200, json=[KEYWORD]))
    api.put(f"{NA}/sb/keywords").mock(
        return_value=Response(
            207, json=[{"code": "INVALID_ARGUMENT", "description": "bid below minimum"}]
        )
    )
    result = us.sb.keywords.update([{"keywordId": 101, "bid": 0.01}])
    assert not result.ok
    assert result.errors[0].message == "bid below minimum"


def test_update_over_100_keywords_is_sent_in_chunks(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    def respond(request: Request) -> Response:
        sent = json.loads(request.content)
        return Response(207, json=[{"code": "SUCCESS", "keywordId": k["keywordId"]} for k in sent])

    put = api.put(f"{NA}/sb/keywords").mock(side_effect=respond)
    items = [{"keywordId": i, "adGroupId": 1, "campaignId": 2, "bid": 1.0} for i in range(150)]
    result = us.sb.keywords.update(items)
    assert [len(json.loads(c.request.content)) for c in put.calls] == [100, 50]
    assert result.successes[120].id == "120"


def test_plan_apply_and_rollback_restore_the_old_bid(
    api: respx.MockRouter, tools: AdsTools
) -> None:
    api.get(f"{NA}/sb/keywords").mock(
        side_effect=[
            Response(200, json=[KEYWORD]),  # plan build
            Response(200, json=[KEYWORD]),  # drift check
            Response(200, json=[KEYWORD]),  # parent ids for the update
        ]
    )
    put = api.put(f"{NA}/sb/keywords").mock(
        return_value=Response(207, json=[{"code": "SUCCESS", "keywordId": 101}])
    )
    planned = tools.plan_update("US", "sb_keywords", [{"keywordId": "101", "bid": 0.95}])
    assert (
        "| update | sb.keywords | 101 | mystery novels [phrase] | bid | 0.75 | 0.95 |"
        in (planned["table"])
    )
    assert not put.called

    applied = tools.apply_plan(planned["plan_id"], planned["fingerprint"])
    assert applied["ok"] is True
    rollback = tools.get_plan(applied["rollback_plan_id"])
    assert "| bid | 0.95 | 0.75 |" in rollback["table"]


def test_created_negatives_roll_back_by_archiving_each_one(
    api: respx.MockRouter, tools: AdsTools
) -> None:
    post = api.post(f"{NA}/sb/negativeKeywords").mock(
        return_value=Response(
            207,
            json=[
                {"code": "SUCCESS", "keywordId": 901},
                {"code": "SUCCESS", "keywordId": 902},
            ],
        )
    )
    items = [
        {"campaignId": "303", "adGroupId": "202", "keywordText": t, "matchType": "negativeExact"}
        for t in ("free pdf", "audiobook")
    ]
    planned = tools.plan_create("US", "sb_negative_keywords", items)
    applied = tools.apply_plan(planned["plan_id"], planned["fingerprint"])
    assert applied["created_ids"] == {"create sb.negative_keywords": ["901", "902"]}
    sent = json.loads(post.calls.last.request.content)
    assert sent[0] == {
        "campaignId": 303,
        "adGroupId": 202,
        "keywordText": "free pdf",
        "matchType": "negativeExact",
    }

    deletes = [
        api.delete(f"{NA}/sb/negativeKeywords/{i}").mock(
            return_value=Response(200, json={"code": "SUCCESS", "keywordId": i})
        )
        for i in (901, 902)
    ]
    rollback = tools.get_plan(applied["rollback_plan_id"])
    undone = tools.apply_plan(rollback["plan_id"], rollback["fingerprint"], check_drift=False)
    assert undone["ok"] is True
    assert all(d.called for d in deletes)


def test_archiving_a_missing_keyword_is_an_item_error(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    api.delete(f"{NA}/sb/keywords/5").mock(return_value=Response(404, json={"code": "NOT_FOUND"}))
    result = us.sb.keywords.delete([5])
    assert not result.ok
    assert result.errors[0].code == "NOT_FOUND"


def test_campaign_placement_premium_goes_through_the_v4_batch_contract(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    put = api.put(f"{NA}/sb/v4/campaigns").mock(
        return_value=Response(
            207, json={"campaigns": {"success": [{"index": 0, "campaignId": "303"}], "error": []}}
        )
    )
    bidding = {
        "bidOptimization": False,
        "bidAdjustmentsByPlacement": [{"placement": "TOP_OF_SEARCH", "percentage": 60}],
    }
    result = us.sb.campaigns.update([{"campaignId": "303", "bidding": bidding, "goal": "x"}])
    assert result.ok
    # goal is not updatable and is dropped rather than sent and rejected.
    assert json.loads(put.calls.last.request.content) == {
        "campaigns": [{"campaignId": "303", "bidding": bidding}]
    }
    assert put.calls.last.request.headers["Content-Type"] == (
        "application/vnd.sbcampaignresource.v4+json"
    )


def test_campaign_updates_respect_the_v4_limit_of_ten(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    def respond(request: Request) -> Response:
        sent = json.loads(request.content)["campaigns"]
        success = [{"index": i, "campaignId": c["campaignId"]} for i, c in enumerate(sent)]
        return Response(207, json={"campaigns": {"success": success}})

    put = api.put(f"{NA}/sb/v4/campaigns").mock(side_effect=respond)
    us.sb.campaigns.update([{"campaignId": str(i), "budget": 10.0} for i in range(12)])
    assert [len(json.loads(c.request.content)["campaigns"]) for c in put.calls] == [10, 2]


def test_unknown_entity_names_list_the_sponsored_brands_ones(tools: AdsTools) -> None:
    # sb_billboards is not an entity. sb_ads and sb_ad_groups are, so they cannot stand in
    # for an unknown name here.
    with pytest.raises(ValueError, match="sb_negative_keywords"):
        tools.plan_update("US", "sb_billboards", [])


# --- ad groups and ads (v4) ---------------------------------------------------------------

# Invented ids, ASINs and copy. Nothing here comes from a real account.
AD_GROUP = {"adGroupId": "404", "campaignId": "303", "name": "mystery ad group", "state": "ENABLED"}
AD_CREATIVE = {
    "brandName": "Invented Books",
    "headline": "Three mysteries to start with",
    "asins": ["B000000001", "B000000002", "B000000003"],
}


def test_ad_group_create_posts_to_the_shared_v4_path(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    post = api.post(f"{NA}/sb/v4/adGroups").mock(
        return_value=Response(
            207, json={"adGroups": {"success": [{"index": 0, "adGroupId": "404"}], "error": []}}
        )
    )
    result = us.sb.ad_groups.create([AD_GROUP])
    assert result.ok
    assert result.successes[0].id == "404"
    assert json.loads(post.calls.last.request.content) == {"adGroups": [AD_GROUP]}
    assert post.calls.last.request.headers["Content-Type"] == (
        "application/vnd.sbadgroupresource.v4+json"
    )


def test_ad_create_posts_to_the_endpoint_for_its_format_and_drops_ad_format(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    post = api.post(f"{NA}/sb/v4/ads/productCollection").mock(
        return_value=Response(
            207, json={"ads": {"success": [{"index": 0, "adId": "505"}], "error": []}}
        )
    )
    result = us.sb.ads.create(
        [
            {
                "adGroupId": "404",
                "name": "mystery ad",
                "state": "ENABLED",
                "adFormat": "productCollection",
                "creative": AD_CREATIVE,
                "landingPage": {"pageType": "DETAIL_PAGE", "asins": ["B000000001"]},
            }
        ]
    )
    assert result.ok
    assert result.successes[0].id == "505"
    sent = json.loads(post.calls.last.request.content)["ads"][0]
    # adFormat chooses the endpoint and is not a field Amazon accepts in the body.
    assert "adFormat" not in sent
    assert sent["creative"] == AD_CREATIVE
    assert post.calls.last.request.headers["Content-Type"] == (
        "application/vnd.sbadresource.v4+json"
    )


def test_ad_create_defaults_to_the_collections_format(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    post = api.post(f"{NA}/sb/v4/ads/productCollection").mock(
        return_value=Response(207, json={"ads": {"success": [{"index": 0, "adId": "505"}]}})
    )
    us.sb.ads.create([{"adGroupId": "404", "name": "mystery ad", "state": "ENABLED"}])
    assert post.called


def test_ad_create_refuses_to_mix_formats_because_207_indexes_are_per_request(
    us: ProfileClient,
) -> None:
    with pytest.raises(ValueError, match="one call per format"):
        us.sb.ads.create(
            [
                {"adGroupId": "404", "adFormat": "productCollection"},
                {"adGroupId": "404", "adFormat": "storeSpotlight"},
            ]
        )


def test_ad_create_rejects_a_format_with_no_endpoint(us: ProfileClient) -> None:
    with pytest.raises(ValueError, match="unknown Sponsored Brands ad format"):
        us.sb.ads.create([{"adGroupId": "404", "adFormat": "billboard"}])


def test_ad_update_and_list_use_the_shared_v4_contract(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    listed = api.post(f"{NA}/sb/v4/ads/list").mock(
        return_value=Response(200, json={"ads": [{"adId": "505", "adGroupId": "404"}]})
    )
    assert [a.ad_id for a in us.sb.ads.list()] == ["505"]
    assert listed.called

    put = api.put(f"{NA}/sb/v4/ads").mock(
        return_value=Response(207, json={"ads": {"success": [{"index": 0, "adId": "505"}]}})
    )
    result = us.sb.ads.update([{"adId": "505", "state": "PAUSED", "adGroupId": "404"}])
    assert result.ok
    # adGroupId is not updatable on an ad and is dropped rather than sent and rejected.
    assert json.loads(put.calls.last.request.content) == {
        "ads": [{"adId": "505", "state": "PAUSED"}]
    }


# The creative on a manual collection ad, as its own update endpoint spells it.
MANUAL_CREATIVE = {
    "brandName": "Invented Books",
    "title": "Three mysteries to start with",
    "asins": ["B000000001", "B000000002", "B000000003"],
}


def creatives_ok(ad_id: str = "505", version: str = "2") -> Response:
    return Response(
        207,
        json={
            "creatives": {
                "success": [{"index": 0, "adId": ad_id, "creativeVersion": version}],
                "error": [],
            }
        },
    )


def test_ad_update_sends_a_creative_to_the_creative_endpoint_and_never_to_the_ad_row(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """PUT /sb/v4/ads accepts adId, name and state only. Amazon drops a creative sent
    there and still answers 207 SUCCESS, so the ad keeps its old products while the write
    reports as applied. Routing it to the creative endpoint is what makes the change real.
    """
    put = api.put(f"{NA}/sb/v4/ads").mock(
        return_value=Response(207, json={"ads": {"success": [{"index": 0, "adId": "505"}]}})
    )
    post = api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())

    result = us.sb.ads.update(
        [{"adId": "505", "adFormat": "manualCollection", "creative": MANUAL_CREATIVE}]
    )

    assert result.ok
    assert not put.called
    assert json.loads(post.calls.last.request.content) == {
        "ads": [{"adId": "505", "creative": MANUAL_CREATIVE}]
    }
    assert post.calls.last.request.headers["Content-Type"] == (
        "application/vnd.sbadresource.v4+json"
    )


def test_ad_update_reads_the_successes_amazon_returns_under_creatives(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """The creative endpoint answers under "creatives" while the request is sent under
    "ads". Parsing the answer with the request's key finds no results, so a published
    creative version would be reported back as nothing having happened.
    """
    api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok(version="4"))

    result = us.sb.ads.update(
        [{"adId": "505", "adFormat": "manualCollection", "creative": MANUAL_CREATIVE}]
    )

    assert result.ok
    assert [(s.index, s.id) for s in result.successes] == [(0, "505")]


def test_ad_update_drops_the_creative_fields_read_back_but_not_accepted(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """A read returns collectionType, creativeStatus and creativeVersion inside the
    creative, and a caller editing an ad naturally sends the object straight back. The
    update schema names none of them, so they are dropped rather than risking the request.
    """
    post = api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())

    us.sb.ads.update(
        [
            {
                "adId": "505",
                "adFormat": "manualCollection",
                "creative": {
                    **MANUAL_CREATIVE,
                    "type": "MANUAL_COLLECTION",
                    "collectionType": "THEMED",
                    "creativeStatus": "PUBLISHED",
                    "creativeVersion": "1",
                },
            }
        ]
    )

    assert json.loads(post.calls.last.request.content)["ads"][0]["creative"] == MANUAL_CREATIVE


def test_ad_update_folds_an_ad_level_landing_page_into_the_creative(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """A read returns landingPage beside the creative on the ad, while the update endpoint
    takes it inside the creative. Passing a read straight back would drop the landing page.
    """
    post = api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())
    page = {"pageType": "PRODUCT_LIST"}

    us.sb.ads.update(
        [
            {
                "adId": "505",
                "adFormat": "manualCollection",
                "creative": MANUAL_CREATIVE,
                "landingPage": page,
            }
        ]
    )

    assert json.loads(post.calls.last.request.content)["ads"][0]["creative"] == {
        **MANUAL_CREATIVE,
        "landingPage": page,
    }


def test_ad_update_keeps_every_result_at_the_index_the_caller_gave_it(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """One call split across two endpoints gets two answers, each numbering its items from
    zero. Without remapping, a caller matching results to its own list by index would read
    a creative failure against the wrong ad.
    """
    api.put(f"{NA}/sb/v4/ads").mock(
        return_value=Response(207, json={"ads": {"success": [{"index": 0, "adId": "606"}]}})
    )
    api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(
        return_value=Response(
            207,
            json={
                "creatives": {
                    "success": [{"index": 1, "adId": "707", "creativeVersion": "2"}],
                    "error": [
                        {
                            "index": 0,
                            "errors": [
                                {
                                    "errorType": "invalidInputError",
                                    "errorValue": {"message": {"message": "bad asin"}},
                                }
                            ],
                        }
                    ],
                }
            },
        )
    )

    result = us.sb.ads.update(
        [
            {"adId": "505", "adFormat": "manualCollection", "creative": MANUAL_CREATIVE},
            {"adId": "606", "state": "PAUSED"},
            {"adId": "707", "adFormat": "manualCollection", "creative": MANUAL_CREATIVE},
        ]
    )

    assert [e.index for e in result.errors] == [0]
    assert [(s.index, s.id) for s in result.successes] == [(1, "606"), (2, "707")]


def test_ad_update_refuses_one_item_that_changes_both_its_name_and_its_creative(
    us: ProfileClient,
) -> None:
    """The two go to different endpoints, and Amazon numbers results by position in each
    request, so one item cannot be reported at one index twice. Splitting it silently
    would hide a half-applied change.
    """
    with pytest.raises(ValueError, match="not both in one item"):
        us.sb.ads.update(
            [
                {
                    "adId": "505",
                    "adFormat": "manualCollection",
                    "name": "renamed",
                    "creative": MANUAL_CREATIVE,
                }
            ]
        )


def test_ad_update_needs_an_ad_format_before_it_can_send_a_creative(
    us: ProfileClient,
) -> None:
    """The endpoint path and the fields it accepts both come from the format. Guessing one
    would post a creative to another format's endpoint.
    """
    with pytest.raises(ValueError, match="needs adFormat"):
        us.sb.ads.update([{"adId": "505", "creative": MANUAL_CREATIVE}])


def test_ad_update_refuses_a_format_whose_update_body_amazon_does_not_document(
    us: ProfileClient,
) -> None:
    """Only manualCollection and autoCollection have a documented update body. Sending a
    guessed shape to a video creative endpoint is the same silent-success risk again.
    """
    with pytest.raises(ValueError, match="cannot update a 'video' creative"):
        us.sb.ads.update([{"adId": "505", "adFormat": "video", "creative": MANUAL_CREATIVE}])


def test_ad_creatives_lists_every_version_so_moderation_can_be_told_from_a_lost_write(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """A read of the ad returns the published creative alone, so an ad awaiting moderation
    is indistinguishable from one whose update never landed. This list is the difference.
    """
    listed = api.post(f"{NA}/sb/ads/creatives/list").mock(
        side_effect=[
            Response(
                200,
                json={
                    "creatives": [
                        {"adId": "505", "creativeVersion": "1", "creativeStatus": "PUBLISHED"}
                    ],
                    "nextToken": "more",
                },
            ),
            Response(
                200,
                json={
                    "creatives": [
                        {
                            "adId": "505",
                            "creativeVersion": "2",
                            "creativeStatus": "SUBMITTED_FOR_MODERATION",
                        }
                    ]
                },
            ),
        ]
    )

    versions = us.sb.ads.creatives("505")

    assert [(c["creativeVersion"], c["creativeStatus"]) for c in versions] == [
        ("1", "PUBLISHED"),
        ("2", "SUBMITTED_FOR_MODERATION"),
    ]
    assert json.loads(listed.calls[0].request.content) == {"adId": "505"}
    assert json.loads(listed.calls[1].request.content) == {"adId": "505", "nextToken": "more"}
    assert listed.calls.last.request.headers["Content-Type"] == (
        "application/vnd.sbAdCreativeResource.v4+json"
    )


def test_the_mcp_server_lists_sponsored_brands_ad_groups_and_ads(
    api: respx.MockRouter, tools: AdsTools
) -> None:
    api.post(f"{NA}/sb/v4/adGroups/list").mock(
        return_value=Response(200, json={"adGroups": [AD_GROUP]})
    )
    assert tools.list_entities("US", "sb_ad_groups")["sb_ad_groups"][0]["adGroupId"] == "404"

    api.post(f"{NA}/sb/v4/ads/list").mock(
        return_value=Response(200, json={"ads": [{"adId": "505", "adGroupId": "404"}]})
    )
    assert tools.list_entities("US", "sb_ads")["sb_ads"][0]["adId"] == "505"


def test_keyword_create_drops_state_because_the_endpoint_refuses_it(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    post = api.post(f"{NA}/sb/keywords").mock(
        return_value=Response(207, json=[{"code": "SUCCESS", "keywordId": 101}])
    )
    result = us.sb.keywords.create(
        [
            {
                "campaignId": 303,
                "adGroupId": 202,
                "keywordText": "mystery novels",
                "matchType": "phrase",
                "bid": 0.95,
                "state": "enabled",
            }
        ]
    )
    assert result.ok
    # POST /sb/keywords answers INVALID_ARGUMENT when state is sent, and a created keyword
    # is enabled anyway, so state is dropped rather than passed through to be rejected.
    sent = json.loads(post.calls.last.request.content)[0]
    assert "state" not in sent
    assert sent["keywordText"] == "mystery novels"


def test_negative_keyword_create_also_drops_state(api: respx.MockRouter, us: ProfileClient) -> None:
    post = api.post(f"{NA}/sb/negativeKeywords").mock(
        return_value=Response(207, json=[{"code": "SUCCESS", "keywordId": 909}])
    )
    us.sb.negative_keywords.create(
        [
            {
                "campaignId": 303,
                "adGroupId": 202,
                "keywordText": "free pdf",
                "matchType": "negativeExact",
                "state": "enabled",
            }
        ]
    )
    assert "state" not in json.loads(post.calls.last.request.content)[0]


# Invented target. Nothing here comes from a real account.
TARGET = {
    "targetId": 501,
    "adGroupId": 202,
    "campaignId": 303,
    "expressions": [{"type": "asinSameAs", "value": "B000TEST01"}],
    "resolvedExpressions": [{"type": "asinSameAs", "value": "B000TEST01"}],
    "state": "enabled",
    "bid": 0.85,
}


def test_target_list_follows_next_token_and_sends_filters(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    # Missing the token would silently drop every target past the first page.
    route = api.post(f"{NA}/sb/targets/list").mock(
        side_effect=[
            Response(200, json={"targets": [TARGET], "nextToken": "page2"}),
            Response(200, json={"targets": [{**TARGET, "targetId": 502}]}),
        ]
    )
    found = us.sb.targets.list(campaign_ids=[303])
    assert [t.target_id for t in found] == [501, 502]
    first, second = (json.loads(c.request.content) for c in route.calls)
    assert {"filterType": "CAMPAIGN_ID", "values": ["303"]} in first["filters"]
    assert {"filterType": "TARGETING_STATE", "values": ["enabled", "paused"]} in first["filters"]
    assert second["nextToken"] == "page2"


def test_target_get_many_filters_by_id_itself(api: respx.MockRouter, us: ProfileClient) -> None:
    # Amazon has no target id filter, so an unfiltered list must be narrowed here, keyed
    # by the id as a string the way every other resource keys get_many.
    api.post(f"{NA}/sb/targets/list").mock(
        return_value=Response(
            200, json={"targets": [TARGET, {**TARGET, "targetId": 502, "state": "archived"}]}
        )
    )
    found = us.sb.targets.get_many([502])
    assert list(found) == ["502"]
    assert found["502"].state == "archived"


def test_target_update_reads_both_result_lists_by_request_index(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    # Amazon answers 200 with its own two lists. Read as a 207 body, every row would come
    # back unanswered and an applied plan would look like it did nothing.
    api.post(f"{NA}/sb/targets/list").mock(
        return_value=Response(200, json={"targets": [TARGET, {**TARGET, "targetId": 502}]})
    )
    put = api.put(f"{NA}/sb/targets").mock(
        return_value=Response(
            200,
            json={
                "updateTargetSuccessResults": [{"targetId": 502, "targetRequestIndex": 1}],
                "updateTargetErrorResults": [
                    {
                        "targetId": 501,
                        "targetRequestIndex": 0,
                        "code": "INVALID_ARGUMENT",
                        "details": "bid too low",
                    }
                ],
            },
        )
    )
    result = us.sb.targets.update(
        [{"targetId": "501", "bid": 0.01}, {"targetId": "502", "bid": 0.95, "state": "PAUSED"}]
    )
    assert [(s.index, s.id) for s in result.successes] == [(1, "502")]
    assert [(e.index, e.code, e.message) for e in result.errors] == [
        (0, "INVALID_ARGUMENT", "bid too low")
    ]
    assert json.loads(put.calls.last.request.content) == {
        "targets": [
            {"targetId": 501, "adGroupId": 202, "campaignId": 303, "bid": 0.01},
            {"targetId": 502, "adGroupId": 202, "campaignId": 303, "bid": 0.95, "state": "paused"},
        ]
    }


def test_target_plan_applies_through_the_resource_kind(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    # The plan reads lower-case state and the bid as before values; the drift check then
    # compares them with a fresh read, so both reads must agree on the shape.
    api.post(f"{NA}/sb/targets/list").mock(return_value=Response(200, json={"targets": [TARGET]}))
    api.put(f"{NA}/sb/targets").mock(
        return_value=Response(
            200,
            json={"updateTargetSuccessResults": [{"targetId": 501, "targetRequestIndex": 0}]},
        )
    )
    plan = us.resource("sb.targets").plan_update([{"targetId": "501", "bid": 1.1}])
    assert [(c.id, c.before, c.after) for c in plan.changes] == [
        ("501", {"bid": 0.85}, {"bid": 1.1})
    ]
    applied = plan.apply(us, check_drift=True)
    assert all(r.ok for r in applied.results.values())


def test_target_list_stays_within_amazons_three_filters(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    # Amazon allows three filters, each type once. Every state is the same as no state
    # filter, so it is left out; a fourth filter is refused here rather than sent as a 400.
    route = api.post(f"{NA}/sb/targets/list").mock(return_value=Response(200, json={"targets": []}))
    us.sb.targets.list(
        campaign_ids=[303], ad_group_ids=[202], states=None, filters={"CREATIVE_TYPE": ["video"]}
    )
    sent = json.loads(route.calls.last.request.content)["filters"]
    assert sorted(f["filterType"] for f in sent) == ["AD_GROUP_ID", "CAMPAIGN_ID", "CREATIVE_TYPE"]
    with pytest.raises(ValueError, match="at most 3"):
        us.sb.targets.list(
            campaign_ids=[303], ad_group_ids=[202], filters={"CREATIVE_TYPE": ["video"]}
        )
    with pytest.raises(ValueError, match="TARGETING_STATE"):
        us.sb.targets.list(filters={"TARGETING_STATE": ["archived"]})


def test_a_creative_field_the_format_cannot_apply_is_refused_not_dropped(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """A field Amazon will not apply must never be reported as applied.

    The creative endpoint replaces the creative instead of patching it and answers 207
    SUCCESS for a body it only partly understands, so a key this format's update schema
    does not list has to stop the call. Filtering it away silently is how a caller ends up
    told that a change landed when the live ad still shows the old value.
    """
    api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())

    with pytest.raises(ValueError, match="does not take asinExclusions"):
        us.sb.ads.update(
            [
                {
                    "adId": "505",
                    "adFormat": "manualCollection",
                    "creative": {**MANUAL_CREATIVE, "asinExclusions": ["B000000009"]},
                }
            ]
        )


def test_an_auto_collection_landing_page_is_refused(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """autoCollection's update schema has no landingPage, asins or title.

    Asking to move an autoCollection ad's landing page used to send an empty creative and
    report success, which is the same silent loss as sending a creative to PUT /sb/v4/ads.
    """
    api.post(f"{NA}/sb/ads/creatives/autoCollection").mock(return_value=creatives_ok())

    with pytest.raises(ValueError, match="does not take landingPage"):
        us.sb.ads.update(
            [
                {
                    "adId": "505",
                    "adFormat": "autoCollection",
                    "landingPage": {"pageType": "STORE", "url": "https://example.test/store"},
                }
            ]
        )


def test_a_creative_of_read_only_fields_alone_is_refused(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """Read-only keys are dropped, so a creative holding nothing else would send an empty
    body: accepted by Amazon, applying nothing, reported as applied."""
    api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())

    with pytest.raises(ValueError, match="names no field"):
        us.sb.ads.update(
            [
                {
                    "adId": "505",
                    "adFormat": "manualCollection",
                    "creative": {"creativeStatus": "PUBLISHED", "creativeVersion": "1"},
                }
            ]
        )


def test_the_rollback_of_a_creative_update_can_be_sent(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """The generated rollback of a creative update has to reach the creative endpoint.

    adFormat picks that endpoint and is not a field of the ad, so it has no before value
    and the inversion used to leave it out; the rollback then raised before sending
    anything, which left an applied creative change with no working undo.
    """
    forward = ChangePlan.new(
        profile_id="1",
        country_code="US",
        changes=[
            PlannedChange(
                kind="sb.ads",
                id="505",
                op="update",
                before={"creative": dict(MANUAL_CREATIVE)},
                after={
                    "adFormat": "manualCollection",
                    "creative": {**MANUAL_CREATIVE, "title": "Three more mysteries"},
                },
            )
        ],
    )

    rollback = forward.inverse()
    assert rollback.changes[0].after["adFormat"] == "manualCollection"
    assert "adFormat" not in rollback.changes[0].before
    assert any("published" in w for w in rollback.warnings)

    post = api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())
    item = dict(rollback.changes[0].after)
    result = us.sb.ads.update([{"adId": rollback.changes[0].id, **item}])

    assert result.ok
    assert json.loads(post.calls.last.request.content)["ads"][0]["creative"] == MANUAL_CREATIVE


def test_a_misspelt_field_on_an_ad_update_is_refused(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """PUT /sb/v4/ads answers success for a body holding nothing but the id.

    A key the ad row cannot change was filtered away, so an update naming only such keys
    went out as {"adId": ...} and came back as one success: the same silent loss as sending
    a creative there, and the likeliest way to hit it is a typo.
    """
    put = api.put(f"{NA}/sb/v4/ads").mock(
        return_value=Response(
            207, json={"ads": {"success": [{"index": 0, "adId": "505"}], "error": []}}
        )
    )

    with pytest.raises(ValueError, match="does not take creatve, headline"):
        us.sb.ads.update([{"adId": "505", "creatve": MANUAL_CREATIVE, "headline": "New"}])

    assert not put.calls


def test_an_ad_update_with_nothing_to_change_is_refused(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """An item carrying only its id would be answered with success and change nothing."""
    api.put(f"{NA}/sb/v4/ads").mock(
        return_value=Response(
            207, json={"ads": {"success": [{"index": 0, "adId": "505"}], "error": []}}
        )
    )

    with pytest.raises(ValueError, match="names no field to change"):
        us.sb.ads.update([{"adId": "505", "adGroupId": "404"}])


def test_two_different_landing_pages_in_one_item_are_refused(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """Only one is sent, and which one depended on truthiness, so the other vanished."""
    api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())

    with pytest.raises(ValueError, match="two different landing pages"):
        us.sb.ads.update(
            [
                {
                    "adId": "505",
                    "adFormat": "manualCollection",
                    "landingPage": {"pageType": "PRODUCT_LIST"},
                    "creative": {
                        **MANUAL_CREATIVE,
                        "landingPage": {"pageType": "STORE", "url": "https://example.test/s"},
                    },
                }
            ]
        )


def test_a_creative_without_the_fields_amazon_requires_is_refused(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """The endpoint replaces the creative, so a body naming only the headline publishes an
    ad that has lost its ASINs. An empty value is published rather than ignored."""
    api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())

    with pytest.raises(ValueError, match="leaves out asins, brandName"):
        us.sb.ads.update(
            [{"adId": "505", "adFormat": "manualCollection", "creative": {"title": "New"}}]
        )

    with pytest.raises(ValueError, match="no value for asins"):
        us.sb.ads.update(
            [
                {
                    "adId": "505",
                    "adFormat": "manualCollection",
                    "creative": {**MANUAL_CREATIVE, "asins": []},
                }
            ]
        )


def test_a_creative_endpoint_failure_keeps_what_the_ad_row_already_applied(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """One call can reach both endpoints, and the first is applied before the second runs.

    Letting the second request's error out threw the accepted name change away, leaving the
    caller with no record of it and so nothing to roll back.
    """
    put = api.put(f"{NA}/sb/v4/ads").mock(
        return_value=Response(
            207, json={"ads": {"success": [{"index": 0, "adId": "505"}], "error": []}}
        )
    )
    api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(
        return_value=Response(400, json={"message": "no"})
    )

    result = us.sb.ads.update(
        [
            {"adId": "505", "name": "renamed"},
            {"adId": "707", "adFormat": "manualCollection", "creative": MANUAL_CREATIVE},
        ]
    )

    assert put.calls
    assert [s.index for s in result.successes] == [0]
    assert [e.index for e in result.errors] == [1]


def test_a_creative_row_passes_the_drift_check_once_its_version_is_published(
    api: respx.MockRouter, us: ProfileClient
) -> None:
    """The library's own drift check compared whole objects, so a creative row could never
    pass it: a read always adds creativeStatus and creativeVersion to what was sent."""
    api.post(f"{NA}/sb/v4/ads/list").mock(
        return_value=Response(
            200,
            json={
                "ads": [
                    {
                        "adId": "505",
                        "creative": {
                            **MANUAL_CREATIVE,
                            "creativeStatus": "PUBLISHED",
                            "creativeVersion": "2",
                            "type": "MANUAL_COLLECTION",
                        },
                    }
                ]
            },
        )
    )
    post = api.post(f"{NA}/sb/ads/creatives/manualCollection").mock(return_value=creatives_ok())

    plan = ChangePlan.new(
        profile_id=US_PROFILE,
        country_code="US",
        changes=[
            PlannedChange(
                kind="sb.ads",
                id="505",
                op="update",
                before={"creative": dict(MANUAL_CREATIVE)},
                after={
                    "adFormat": "manualCollection",
                    "creative": {**MANUAL_CREATIVE, "title": "Three more mysteries"},
                },
            )
        ],
    )

    result = plan.apply(us, check_drift=True)

    assert result.ok
    assert post.calls
