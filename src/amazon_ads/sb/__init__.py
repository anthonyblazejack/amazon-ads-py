# Copyright (c) 2026 Anthony Jack
# SPDX-License-Identifier: Apache-2.0
"""Sponsored Brands campaign management: campaigns, ad groups and ads (v4), keywords,
negative keywords and product targets (v3).

Sponsored Brands campaigns (``/sb/v4/campaigns``) follow the same list, update and 207
contract as Sponsored Products v3, so they reuse :class:`~amazon_ads.sp.resource.SpResource`
with a smaller batch and id-filter limit (10, from the v4 spec).

Sponsored Brands keywords and negative keywords are still on the older v3 API, which works
differently, and :class:`SbV3Resource` adapts it to the same interface so change plans
treat both products alike:

* listing is ``GET`` with comma-delimited query filters and ``startIndex`` / ``count`` paging,
* create and update send a bare JSON array of at most 100 items and answer 207 with a
  list of ``{"code": "SUCCESS", "keywordId": ...}`` in request order,
* an update must carry the keyword's ``adGroupId`` and ``campaignId`` as well as its id,
* archiving is ``DELETE /sb/keywords/{keywordId}``, one keyword per request,
* ids are integers and states are lower case (``enabled``, ``paused``, ``archived``).

Sponsored Brands product targets are on v3 too, but on a third contract that
:class:`SbTargetsResource` adapts: listing is ``POST /sb/targets/list`` with a ``filters``
array and ``nextToken`` paging (and no target id filter), and an update is
``PUT /sb/targets`` with ``{"targets": [...]}``, answered with HTTP 200 and two lists,
``updateTargetSuccessResults`` and ``updateTargetErrorResults``, matched to the request by
``targetRequestIndex``.

Ad groups follow the shared v4 contract outright. Ads follow it for listing and archiving
only. Each ad format has its own create endpoint, so :class:`SbAdsResource` routes a create
by the item's ``adFormat``, and an update is split in two: ``PUT /sb/v4/ads`` takes an ad's
name and state, while its creative is published as a new version through
``POST /sb/ads/creatives/{adFormat}``. Sending a creative to the first of those is the one
write in this client that Amazon answers with success and does not act on, so the split is
not a convenience.
"""

from __future__ import annotations

import builtins
import dataclasses
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from amazon_ads.batch import BatchError, BatchResult
from amazon_ads.errors import AmazonAdsError, NotFoundError
from amazon_ads.models import (
    SbAd,
    SbAdGroup,
    SbCampaign,
    SbKeyword,
    SbNegativeKeyword,
    SbTarget,
)
from amazon_ads.sp.resource import (
    UNSET,
    EntityInput,
    EntitySpec,
    SpResource,
    _chunks,
    _coerce_object_fields,
    _to_payload,
    _Unset,
)

if TYPE_CHECKING:
    from amazon_ads.client import ProfileClient

CAMPAIGNS = EntitySpec(
    kind="sb.campaigns",
    path="/sb/v4/campaigns",
    media_type="application/vnd.sbcampaignresource.v4+json",
    collection_key="campaigns",
    id_field="campaignId",
    id_filter="campaignIdFilter",
    model=SbCampaign,
    updatable=frozenset(
        {
            "campaignId",
            "name",
            "state",
            "budget",
            "bidding",
            "startDate",
            "endDate",
            "portfolioId",
            "tags",
        }
    ),
    # No object_fields: a Sponsored Brands campaign holds its budget as a flat number
    # beside a sibling budgetType, unlike a Sponsored Products campaign, so "budget": 20
    # is the shape the API wants and must be passed through untouched.
    # The v4 spec caps an update at 10 campaigns and an id filter at 10 ids.
    max_batch=10,
    max_filter_ids=10,
)


AD_GROUPS = EntitySpec(
    kind="sb.ad_groups",
    path="/sb/v4/adGroups",
    media_type="application/vnd.sbadgroupresource.v4+json",
    collection_key="adGroups",
    id_field="adGroupId",
    id_filter="adGroupIdFilter",
    model=SbAdGroup,
    # An ad group carries no bid of its own: the bid lives on the campaign's keywords.
    updatable=frozenset({"adGroupId", "name", "state"}),
    max_batch=10,
    max_filter_ids=10,
)

ADS = EntitySpec(
    kind="sb.ads",
    path="/sb/v4/ads",
    media_type="application/vnd.sbadresource.v4+json",
    collection_key="ads",
    id_field="adId",
    id_filter="adIdFilter",
    model=SbAd,
    # PUT /sb/v4/ads takes these three fields and nothing else. A creative or landing page
    # sent here is dropped by Amazon, which still answers 207 success for the fields it did
    # read, so such an update looks applied and changes nothing. SbAdsResource.update routes
    # those fields to the format's creative endpoint instead of letting them through here.
    updatable=frozenset({"adId", "name", "state"}),
    max_batch=10,
    max_filter_ids=10,
)

# Fields that live on an ad's creative rather than on the ad row.
CREATIVE_FIELDS = frozenset({"creative", "landingPage"})

# The creative fields each format's update endpoint accepts, from the v4 request schemas.
# Amazon documents an update body for these two formats only; the other endpoints under
# /sb/ads/creatives are "create a new version" calls whose body the spec does not describe,
# so this client refuses to guess at them. A read returns more than these fields
# (creativeStatus, creativeVersion and the collection type), and those are dropped rather
# than sent back, the way an ordinary update drops fields Amazon will not change.
CREATIVE_UPDATABLE: Mapping[str, frozenset[str]] = {
    "autoCollection": frozenset(
        {"asinExclusions", "brandLogoAssetID", "brandLogoCrop", "brandName"}
    ),
    "manualCollection": frozenset(
        {"asins", "brandLogoAssetID", "brandLogoCrop", "brandName", "landingPage", "title"}
    ),
}

# What each format's update schema requires. The endpoint replaces the creative instead of
# patching it, so a body without these publishes an ad that has lost them.
CREATIVE_REQUIRED: Mapping[str, frozenset[str]] = {
    "manualCollection": frozenset({"asins", "brandName"}),
    "autoCollection": frozenset({"brandName"}),
}

# Keys a read returns on the ad row that an update cannot send. A caller editing an ad it
# has just read passes the whole row back, so these are dropped; any other unknown key is
# refused, because PUT /sb/v4/ads answers success for a body holding nothing but the id.
AD_READ_ONLY = frozenset({"adGroupId", "campaignId", "extendedData"})

# Keys a creative read returns that no update body accepts. They are dropped rather than
# sent back, so a caller can pass a creative it has just read. Any other unrecognised key
# is refused instead of dropped: the whole point of this module's creative handling is
# that a field Amazon will not apply must never be reported as applied.
CREATIVE_READ_ONLY = frozenset({"collectionType", "creativeStatus", "creativeVersion", "type"})

# Amazon answers a creative update under "creatives", not under "ads" as the request is
# sent, and names the new version in each success entry.
CREATIVES_RESULT_KEY = "creatives"
CREATIVES_PATH = "/sb/ads/creatives"
CREATIVES_LIST_MEDIA_TYPE = "application/vnd.sbAdCreativeResource.v4+json"

# The ad formats that have a create endpoint under /sb/v4/ads/{format}. The console calls
# productCollection "Collections": a brand headline beside several of the brand's products.
AD_FORMATS = (
    "productCollection",
    "productCollectionExtended",
    "storeSpotlight",
    "video",
    "brandVideo",
    "autoCollection",
    "manualCollection",
)
DEFAULT_AD_FORMAT = "productCollection"


class SbAdsResource(SpResource[SbAd]):
    """Sponsored Brands ads (v4).

    Listing, updating and archiving use the shared contract. Creation does not: there is
    no ``POST /sb/v4/ads``, only one endpoint per ad format, so :meth:`create` posts to
    ``/sb/v4/ads/{adFormat}`` and defaults to ``productCollection``.

    Every item in one call must ask for the same format. Amazon reports per-item results
    by their position in the request, so splitting one call across two endpoints would
    renumber them; callers with two formats make two calls.
    """

    def create(self, items: Sequence[EntityInput]) -> BatchResult[dict[str, Any]]:
        payloads = [_coerce_object_fields(_to_payload(item), self.spec) for item in items]
        formats = {str(p.pop("adFormat", None) or DEFAULT_AD_FORMAT) for p in payloads}
        if len(formats) > 1:
            raise ValueError(
                "one create call cannot mix Sponsored Brands ad formats "
                f"({', '.join(sorted(formats))}); send one call per format"
            )
        ad_format = formats.pop() if formats else DEFAULT_AD_FORMAT
        if ad_format not in AD_FORMATS:
            raise ValueError(
                f"unknown Sponsored Brands ad format {ad_format!r}; "
                f"expected one of {', '.join(AD_FORMATS)}"
            )
        return self._write("POST", f"{self.spec.path}/{ad_format}", payloads)

    def update(self, items: Sequence[EntityInput]) -> BatchResult[dict[str, Any]]:
        """Update ads, sending creative changes to the endpoint that can apply them.

        An ad's name and state are changed with ``PUT /sb/v4/ads``. Its creative is not:
        that request accepts only ``adId``, ``name`` and ``state``, and Amazon answers
        success for those while dropping anything else, so a creative sent there is lost
        without an error. A creative change goes to
        ``POST /sb/ads/creatives/{adFormat}``, which publishes a new creative version, and
        the item must name its ``adFormat`` because the path and the accepted fields
        depend on it.

        A landing page is accepted inside the creative on this endpoint, while a read
        returns it beside the creative on the ad, so ``landingPage`` given at the ad level
        is folded into the creative here.

        One item changes either its creative or its name and state, not both: the two go to
        different endpoints, and Amazon reports results by position in the request, so one
        item cannot carry one index in two answers.
        """
        creative_items: builtins.list[tuple[int, str, dict[str, Any]]] = []
        plain_items: builtins.list[tuple[int, dict[str, Any]]] = []
        for position, item in enumerate(items):
            payload = _to_payload(item)
            if self.spec.id_field not in payload:
                raise ValueError(f"Update items need {self.spec.id_field}: {payload}")
            unknown = sorted(
                set(payload) - self.spec.updatable - CREATIVE_FIELDS - AD_READ_ONLY - {"adFormat"}
            )
            if unknown:
                raise ValueError(
                    f"a Sponsored Brands ad update does not take {', '.join(unknown)} "
                    f"({payload[self.spec.id_field]}); PUT /sb/v4/ads changes "
                    f"{', '.join(sorted(self.spec.updatable - {self.spec.id_field}))}, a "
                    "creative goes to the creatives endpoint, and a key neither takes is "
                    "sent as nothing while Amazon still answers success"
                )
            wanted = {k: v for k, v in payload.items() if k in CREATIVE_FIELDS}
            named = {k for k in payload if k in self.spec.updatable} - {self.spec.id_field}
            if not wanted and not named:
                raise ValueError(
                    f"a Sponsored Brands ad update for {payload[self.spec.id_field]} names "
                    "no field to change; it would be sent as the id alone and answered with "
                    "success"
                )
            if wanted and named:
                raise ValueError(
                    "a Sponsored Brands ad update changes either its creative or its "
                    f"{', '.join(sorted(named))}, not both in one item "
                    f"({payload[self.spec.id_field]}): Amazon takes them on different "
                    "endpoints, so send one call for each"
                )
            if wanted:
                creative_items.append(
                    (
                        position,
                        self._creative_format(payload),
                        {
                            self.spec.id_field: payload[self.spec.id_field],
                            "creative": self._creative_payload(payload, wanted),
                        },
                    )
                )
            else:
                plain_items.append((position, self._update_payload(item)))

        result: BatchResult[dict[str, Any]] = BatchResult()
        if plain_items:
            sent = [_coerce_object_fields(p, self.spec) for _, p in plain_items]
            result.extend(
                _at_positions(self._write("PUT", self.spec.path, sent), [i for i, _ in plain_items])
            )
        by_format: dict[str, builtins.list[tuple[int, dict[str, Any]]]] = {}
        for position, ad_format, payload in creative_items:
            by_format.setdefault(ad_format, []).append((position, payload))
        for ad_format, group in by_format.items():
            try:
                answer = self._write(
                    "POST",
                    f"{CREATIVES_PATH}/{ad_format}",
                    [p for _, p in group],
                    result_key=CREATIVES_RESULT_KEY,
                )
            except AmazonAdsError as exc:
                # One call can reach both endpoints, and the name and state sent to the
                # first are already applied by the time the second fails. Letting the
                # error out would throw those results away, and the caller would have no
                # record of what Amazon accepted and so nothing to roll back.
                for index, _ in group:
                    result.errors.append(
                        BatchError(
                            index=index,
                            item=None,
                            code=type(exc).__name__,
                            message=str(exc),
                        )
                    )
                continue
            result.extend(_at_positions(answer, [i for i, _ in group]))
        return result

    def _creative_format(self, payload: Mapping[str, Any]) -> str:
        ad_format = str(payload.get("adFormat") or "")
        if not ad_format:
            raise ValueError(
                "a Sponsored Brands creative update needs adFormat, because each format "
                "has its own endpoint and accepts different fields; expected one of "
                f"{', '.join(sorted(CREATIVE_UPDATABLE))}"
            )
        if ad_format not in CREATIVE_UPDATABLE:
            known = ad_format in AD_FORMATS
            raise ValueError(
                f"this client cannot update a {ad_format!r} creative"
                + (
                    "; Amazon's v4 spec describes an update body only for "
                    f"{', '.join(sorted(CREATIVE_UPDATABLE))}"
                    if known
                    else f"; unknown ad format, expected one of {', '.join(AD_FORMATS)}"
                )
            )
        return ad_format

    @staticmethod
    def _creative_payload(payload: Mapping[str, Any], wanted: Mapping[str, Any]) -> dict[str, Any]:
        """The creative body for one ad, refusing anything the endpoint would not apply.

        The endpoint replaces the creative rather than patching it, so a field left out is
        not inherited from the previous version. A key this format's update schema does not
        list is therefore refused, not filtered away: dropping it would send a body Amazon
        answers with success while applying something other than what was asked for, which
        is the failure this whole path exists to prevent. The keys a read adds and no
        update takes are the one exception and are dropped quietly.
        """
        ad_format = str(payload["adFormat"])
        creative = dict(wanted.get("creative") or {})
        outer = wanted.get("landingPage")
        inner = creative.get("landingPage")
        if outer is not None and inner is not None and outer != inner:
            raise ValueError(
                f"ad {payload.get('adId')} gives two different landing pages, one beside "
                "the creative and one inside it; only one is sent, so say which"
            )
        landing_page = outer if outer is not None else inner
        if landing_page is not None:
            creative["landingPage"] = landing_page
        allowed = CREATIVE_UPDATABLE[ad_format]
        refused = sorted(set(creative) - allowed - CREATIVE_READ_ONLY)
        if refused:
            raise ValueError(
                f"a {ad_format} creative does not take {', '.join(refused)}"
                f" ({payload.get('adId')}); Amazon's update schema for this format accepts"
                f" {', '.join(sorted(allowed))}, and a field it does not accept is dropped"
                " with the answer still reporting success"
            )
        body = {k: v for k, v in creative.items() if k in allowed}
        if not body:
            raise ValueError(
                f"a creative update for ad {payload.get('adId')} names no field this"
                f" {ad_format} endpoint can apply; it would report success and change"
                " nothing"
            )
        empty = sorted(k for k, v in body.items() if v is None or v == "" or v == [])
        if empty:
            raise ValueError(
                f"a {ad_format} creative for ad {payload.get('adId')} has no value for"
                f" {', '.join(empty)}; the endpoint replaces the creative, so an empty"
                " value is published rather than ignored"
            )
        missing = sorted(CREATIVE_REQUIRED.get(ad_format, frozenset()) - set(body))
        if missing:
            raise ValueError(
                f"a {ad_format} creative for ad {payload.get('adId')} leaves out"
                f" {', '.join(missing)}, which Amazon requires; the endpoint replaces the"
                " creative rather than changing part of it, so a field left out is not"
                " carried over from the version before it"
            )
        return body

    def creatives(
        self,
        ad_id: str | int,
        *,
        statuses: Sequence[str] | None = None,
        versions: Sequence[str] | None = None,
    ) -> builtins.list[dict[str, Any]]:
        """Every creative version of one ad, newest first is not guaranteed.

        This is the only way to tell a creative update that Amazon is still moderating
        from one it never applied: a read of the ad returns the published version alone,
        so an ad whose new version is in review looks unchanged. Each entry carries
        ``creativeVersion`` and a ``creativeStatus`` such as
        ``SUBMITTED_FOR_MODERATION``, ``REJECTED_BY_MODERATION`` or ``PUBLISHED``.
        """
        body: dict[str, Any] = {"adId": str(ad_id)}
        if statuses:
            body["creativeStatusFilter"] = list(statuses)
        if versions:
            body["creativeVersionFilter"] = list(versions)
        out: builtins.list[dict[str, Any]] = []
        while True:
            answer = self._client.request(
                "POST",
                f"{CREATIVES_PATH}/list",
                json=body,
                content_type=CREATIVES_LIST_MEDIA_TYPE,
            ).json()
            out.extend(answer.get("creatives") or [])
            token = answer.get("nextToken")
            if not token:
                return out
            body["nextToken"] = token


def _at_positions(
    answer: BatchResult[dict[str, Any]], positions: Sequence[int]
) -> BatchResult[dict[str, Any]]:
    """Move each result's index from its place in one request to its place in the call.

    An ad update is split across endpoints, so a result's index counts within the request
    it was sent in. The caller numbers its items once, and every result must carry that
    number instead.
    """
    moved: BatchResult[dict[str, Any]] = BatchResult()
    for success in answer.successes:
        at = positions[success.index] if 0 <= success.index < len(positions) else -1
        moved.successes.append(dataclasses.replace(success, index=at))
    for error in answer.errors:
        at = positions[error.index] if 0 <= error.index < len(positions) else -1
        moved.errors.append(dataclasses.replace(error, index=at))
    return moved


@dataclass(frozen=True)
class SbV3Spec(EntitySpec[Any]):
    list_accept: str = ""
    write_accept: str = "application/vnd.sbkeywordresponse.v3+json"
    # Every state a "list everything" read asks for.
    all_states: tuple[str, ...] = ("enabled", "paused", "archived")
    # Negative keywords take a single state per request; keywords take a comma list.
    single_state_filter: bool = False
    page_size: int = 500
    # Fields the create endpoint rejects outright, even though a read returns them and an
    # update accepts them. POST /sb/keywords answers INVALID_ARGUMENT "The noted field is
    # not allowed with this API endpoint : state" when state is sent; a created keyword is
    # enabled regardless.
    create_forbidden: frozenset[str] = frozenset({"state"})


KEYWORDS = SbV3Spec(
    kind="sb.keywords",
    path="/sb/keywords",
    media_type="application/json",
    collection_key="keywords",
    id_field="keywordId",
    id_filter="keywordIdFilter",
    model=SbKeyword,
    updatable=frozenset({"keywordId", "state", "bid"}),
    max_batch=100,
    max_filter_ids=100,
    default_states=("enabled", "paused"),
    list_accept="application/vnd.sbkeyword.v3.2+json",
)

NEGATIVE_KEYWORDS = SbV3Spec(
    kind="sb.negative_keywords",
    path="/sb/negativeKeywords",
    media_type="application/json",
    collection_key="negativeKeywords",
    id_field="keywordId",
    id_filter="keywordIdFilter",
    model=SbNegativeKeyword,
    updatable=frozenset({"keywordId", "state"}),
    max_batch=100,
    max_filter_ids=100,
    default_states=("enabled",),
    list_accept="application/vnd.sbnegativekeyword.v3.2+json",
    all_states=("enabled", "archived"),
    single_state_filter=True,
)

# Parent ids an SB v3 update must repeat alongside the keyword id.
_PARENT_FIELDS = ("adGroupId", "campaignId")
_INT_FIELDS = ("keywordId", "adGroupId", "campaignId")


class SbV3Resource(SpResource[Any]):
    """Sponsored Brands v3 keywords or negative keywords behind the SP resource interface."""

    spec: SbV3Spec

    def __init__(self, client: ProfileClient, spec: SbV3Spec) -> None:
        super().__init__(client, spec)

    # --- reads --------------------------------------------------------------------------

    def iter(
        self,
        *,
        ids: Iterable[str | int] | None = None,
        campaign_ids: Iterable[str | int] | None = None,
        ad_group_ids: Iterable[str | int] | None = None,
        states: Iterable[str] | _Unset | None = UNSET,
        name: str | None = None,
        extended: bool = False,
        page_size: int | None = None,
        filters: Mapping[str, Any] | None = None,
    ) -> Iterator[Any]:
        """Yield matching keywords. ``states`` defaults to the spec's default states;
        ``None`` asks for every state. ``filters`` adds query parameters (for example
        ``{"matchTypeFilter": "exact"}``)."""
        if name is not None or extended:
            raise ValueError("Sponsored Brands keywords have no name filter or extended data")
        if isinstance(states, _Unset):
            states = self.spec.default_states
        wanted = [s.lower() for s in states] if states is not None else list(self.spec.all_states)
        base: dict[str, Any] = dict(filters or {})
        if campaign_ids is not None:
            base["campaignIdFilter"] = ",".join(str(i) for i in campaign_ids)
        if ad_group_ids is not None:
            base["adGroupIdFilter"] = ",".join(str(i) for i in ad_group_ids)
        id_chunks: list[list[str] | None] = (
            [list(c) for c in _chunks([str(i) for i in ids], self.spec.max_filter_ids)]
            if ids is not None
            else [None]
        )
        state_groups = [[s] for s in wanted] if self.spec.single_state_filter else [wanted]
        count = page_size or self.spec.page_size
        for id_chunk in id_chunks:
            if id_chunk is not None and not id_chunk:
                continue
            for group in state_groups:
                params = {**base, "stateFilter": ",".join(group), "count": count}
                if id_chunk is not None:
                    params["keywordIdFilter"] = ",".join(id_chunk)
                start = 0
                while True:
                    response = self._client.request(
                        "GET",
                        self.spec.path,
                        params={**params, "startIndex": start},
                        accept=self.spec.list_accept,
                    )
                    rows = response.json() or []
                    for raw in rows:
                        yield self.spec.model.model_validate(raw)
                    if len(rows) < count:
                        break
                    start += len(rows)

    # --- writes -------------------------------------------------------------------------

    def create(self, items: Sequence[EntityInput]) -> BatchResult[dict[str, Any]]:
        """Create keywords or negative keywords.

        Drops the fields the create endpoint refuses, the same way :meth:`update` drops
        fields Amazon treats as read-only, rather than passing them through to be
        rejected.
        """
        payloads = []
        for item in items:
            payload = _normalize(_to_payload(item))
            for field in self.spec.create_forbidden:
                payload.pop(field, None)
            payloads.append(payload)
        return self._write("POST", self.spec.path, payloads)

    def update(self, items: Sequence[EntityInput]) -> BatchResult[dict[str, Any]]:
        """Update keywords. Each item needs ``keywordId`` plus the fields to change; the
        ``adGroupId`` and ``campaignId`` Amazon also requires are read from the account
        when the item does not carry them."""
        payloads = [self._update_payload(item) for item in items]
        need = [str(p["keywordId"]) for p in payloads if any(f not in p for f in _PARENT_FIELDS)]
        current = self.get_many(need) if need else {}
        for payload in payloads:
            entity = current.get(str(payload["keywordId"]))
            if entity is not None:
                data = entity.to_api()
                for parent in _PARENT_FIELDS:
                    if parent not in payload and data.get(parent) is not None:
                        payload[parent] = data[parent]
        return self._write("PUT", self.spec.path, [_normalize(p) for p in payloads])

    def delete(self, ids: Sequence[str | int]) -> BatchResult[dict[str, Any]]:
        """Archive keywords, one ``DELETE`` per id. Archived keywords cannot come back."""
        items = [{"keywordId": int(i)} for i in ids]
        return self._send(items, self._delete_chunk, repeatable=True)

    # --- internals ----------------------------------------------------------------------

    def _delete_chunk(self, chunk: builtins.list[dict[str, Any]]) -> builtins.list[dict[str, Any]]:
        answers = []
        for item in chunk:
            try:
                answers.append(
                    self._client.request(
                        "DELETE",
                        f"{self.spec.path}/{item['keywordId']}",
                        accept=self.spec.write_accept,
                    ).json()
                )
            except NotFoundError as exc:
                answers.append(
                    {"keywordId": item["keywordId"], "code": "NOT_FOUND", "description": str(exc)}
                )
        return answers

    def _update_payload(self, item: EntityInput) -> dict[str, Any]:
        payload = super()._update_payload(item)
        raw = _to_payload(item)
        for parent in _PARENT_FIELDS:
            if parent in raw:
                payload[parent] = raw[parent]
        return _normalize(payload)

    def _write(
        self,
        method: str,
        path: str,
        payloads: builtins.list[dict[str, Any]],
        *,
        request_key: str | None = None,
        result_key: str | None = None,
        result_id_field: str | None = None,
        media_type: str | None = None,
    ) -> BatchResult[dict[str, Any]]:
        # The v3 keyword endpoints send a bare JSON array and answer a list in request
        # order, so there is no wrapper key to override; the arguments are accepted to keep
        # one signature across the resources and are unused here.
        del request_key, result_id_field
        return self._send(
            payloads,
            lambda chunk: self._client.request(
                method,
                path,
                json=chunk,
                content_type=media_type or "application/json",
                accept=self.spec.write_accept,
            ).json(),
            repeatable=method != "POST",
            result_key=result_key,
        )


def _normalize(payload: dict[str, Any]) -> dict[str, Any]:
    """SB v3 wants integer ids and lower-case states."""
    out = dict(payload)
    for key in _INT_FIELDS:
        if out.get(key) is not None:
            out[key] = int(out[key])
    if isinstance(out.get("state"), str):
        out["state"] = out["state"].lower()
    return out


TARGETS = EntitySpec(
    kind="sb.targets",
    path="/sb/targets",
    media_type="application/json",
    collection_key="targets",
    id_field="targetId",
    # The list endpoint has no target id filter; SbTargetsResource filters by id itself.
    id_filter="",
    model=SbTarget,
    updatable=frozenset({"targetId", "state", "bid"}),
    max_batch=100,
    max_filter_ids=100,
    default_states=("enabled", "paused"),
)
_TARGET_LIST_ACCEPT = "application/vnd.sblisttargetsresponse.v3.2+json"
_TARGET_UPDATE_ACCEPT = "application/vnd.updatetargetsresponse.v3+json"
_TARGET_STATES = ("enabled", "paused", "archived")
# The list endpoint takes at most 100 values in one campaign or ad group filter.
_TARGET_FILTER_LIMIT = 100
_TARGET_MAX_FILTERS = 3
_TARGET_INT_FIELDS = ("targetId", "adGroupId", "campaignId")


class SbTargetsResource(SpResource[SbTarget]):
    """Sponsored Brands product targets (v3) behind the SP resource interface.

    Reads and updates work, and so does archiving (an update to state ``archived``).
    Creating targets is not supported by this client yet.
    """

    def iter(
        self,
        *,
        ids: Iterable[str | int] | None = None,
        campaign_ids: Iterable[str | int] | None = None,
        ad_group_ids: Iterable[str | int] | None = None,
        states: Iterable[str] | _Unset | None = UNSET,
        name: str | None = None,
        extended: bool = False,
        page_size: int | None = None,
        filters: Mapping[str, Any] | None = None,
    ) -> Iterator[SbTarget]:
        """Yield matching targets. ``states`` defaults to enabled and paused; ``None`` asks
        for every state. ``ids`` is applied here, after listing, because Amazon offers no
        target id filter. ``filters`` adds entries to the request's ``filters`` array, for
        example ``{"CREATIVE_TYPE": ["video"]}``."""
        if name is not None or extended:
            raise ValueError("Sponsored Brands targets have no name filter or extended data")
        if isinstance(states, _Unset):
            states = self.spec.default_states
        wanted = [s.lower() for s in states] if states is not None else list(_TARGET_STATES)
        id_set = {str(i) for i in ids} if ids is not None else None
        if id_set is not None and not id_set:
            return
        campaign_chunks: list[list[str] | None] = (
            list(_chunks([str(i) for i in campaign_ids], _TARGET_FILTER_LIMIT))
            if campaign_ids is not None
            else [None]
        )
        group_chunks: list[list[str] | None] = (
            list(_chunks([str(i) for i in ad_group_ids], _TARGET_FILTER_LIMIT))
            if ad_group_ids is not None
            else [None]
        )
        # Amazon takes at most three filters and each filter type once. Asking for every state
        # is the same as no state filter, so that one is left out and leaves room for the others.
        extra = [{"filterType": k, "values": list(v)} for k, v in (filters or {}).items()]
        built = {"TARGETING_STATE"} if states is not None else set()
        built |= {"CAMPAIGN_ID"} if campaign_ids is not None else set()
        built |= {"AD_GROUP_ID"} if ad_group_ids is not None else set()
        clash = built & {f["filterType"] for f in extra}
        if clash:
            raise ValueError(
                f"pass {', '.join(sorted(clash))} through its own argument, not filters"
            )
        if len(built) + len(extra) > _TARGET_MAX_FILTERS:
            raise ValueError(
                f"Sponsored Brands target lists take at most {_TARGET_MAX_FILTERS} filters; "
                "list with fewer and filter the rest yourself"
            )
        for campaign_chunk in campaign_chunks:
            for group_chunk in group_chunks:
                if (campaign_chunk is not None and not campaign_chunk) or (
                    group_chunk is not None and not group_chunk
                ):
                    continue
                request_filters: builtins.list[dict[str, Any]] = list(extra)
                if states is not None:
                    request_filters.append({"filterType": "TARGETING_STATE", "values": wanted})
                if campaign_chunk is not None:
                    request_filters.append({"filterType": "CAMPAIGN_ID", "values": campaign_chunk})
                if group_chunk is not None:
                    # The spec types ad group ids here as integers, campaign ids as strings.
                    request_filters.append(
                        {"filterType": "AD_GROUP_ID", "values": [int(g) for g in group_chunk]}
                    )
                body: dict[str, Any] = {"filters": request_filters}
                if page_size:
                    body["maxResults"] = page_size
                while True:
                    payload = (
                        self._client.request(
                            "POST",
                            f"{self.spec.path}/list",
                            json=body,
                            content_type="application/json",
                            accept=_TARGET_LIST_ACCEPT,
                        ).json()
                        or {}
                    )
                    for raw in payload.get("targets") or []:
                        target = self.spec.model.model_validate(raw)
                        if id_set is None or str(target.target_id) in id_set:
                            yield target
                    token = payload.get("nextToken")
                    if not token:
                        break
                    body = {**body, "nextToken": token}

    def create(self, items: Sequence[EntityInput]) -> BatchResult[dict[str, Any]]:
        raise NotImplementedError("creating Sponsored Brands targets is not supported yet")

    def update(self, items: Sequence[EntityInput]) -> BatchResult[dict[str, Any]]:
        """Update targets. Each item needs ``targetId`` plus ``bid`` or ``state``; the
        ``adGroupId`` and ``campaignId`` are read from the account when the item does not
        carry them, the same as Sponsored Brands keywords."""
        payloads = [self._update_payload(item) for item in items]
        need = [str(p["targetId"]) for p in payloads if any(f not in p for f in _PARENT_FIELDS)]
        current = self.get_many(need) if need else {}
        for payload in payloads:
            entity = current.get(str(payload["targetId"]))
            if entity is not None:
                data = entity.to_api()
                for parent in _PARENT_FIELDS:
                    if parent not in payload and data.get(parent) is not None:
                        payload[parent] = data[parent]
        payloads = [_normalize_target(p) for p in payloads]
        return self._send(payloads, self._update_chunk, repeatable=True)

    def delete(self, ids: Sequence[str | int]) -> BatchResult[dict[str, Any]]:
        """Archive targets (an update to state ``archived``). They cannot come back."""
        return self.update([{"targetId": i, "state": "archived"} for i in ids])

    def _update_payload(self, item: EntityInput) -> dict[str, Any]:
        payload = super()._update_payload(item)
        raw = _to_payload(item)
        for parent in _PARENT_FIELDS:
            if parent in raw:
                payload[parent] = raw[parent]
        return _normalize_target(payload)

    def _update_chunk(self, chunk: builtins.list[dict[str, Any]]) -> dict[str, Any]:
        answer = (
            self._client.request(
                "PUT",
                self.spec.path,
                json={"targets": chunk},
                content_type="application/json",
                accept=_TARGET_UPDATE_ACCEPT,
            ).json()
            or {}
        )
        return _target_results_as_multi_status(answer)


def _normalize_target(payload: dict[str, Any]) -> dict[str, Any]:
    """SB v3 targets want integer ids and lower-case states."""
    out = dict(payload)
    for key in _TARGET_INT_FIELDS:
        if out.get(key) is not None:
            out[key] = int(out[key])
    if isinstance(out.get("state"), str):
        out["state"] = out["state"].lower()
    return out


def _target_results_as_multi_status(answer: Mapping[str, Any]) -> dict[str, Any]:
    """Recast a ``PUT /sb/targets`` answer as the ``success`` / ``error`` lists that
    :func:`~amazon_ads.batch.parse_multi_status` reads, keyed by request position.

    Each error item is one ``Error`` (``code`` and ``details``) beside the target id and
    index, so it is wrapped into the ``errors`` list the parser expects.
    """
    success = [
        {"index": int(e.get("targetRequestIndex", 0)), "targetId": e.get("targetId")}
        for e in answer.get("updateTargetSuccessResults") or []
        if isinstance(e, dict)
    ]
    error = []
    for e in answer.get("updateTargetErrorResults") or []:
        if not isinstance(e, dict):
            continue
        error.append(
            {
                "index": int(e.get("targetRequestIndex", 0)),
                "targetId": e.get("targetId"),
                "errors": [
                    {
                        "code": e.get("code"),
                        "message": e.get("details") or e.get("description") or e.get("code"),
                    }
                ],
            }
        )
    return {"targets": {"success": success, "error": error}}


class SponsoredBrands:
    """Sponsored Brands resources for one profile: ``campaigns``, ``ad_groups`` and ``ads``
    (v4), ``keywords``, ``negative_keywords`` and ``targets`` (v3).

    A campaign that can serve needs all three v4 pieces: the campaign, one ad group under
    it, and one ad under that carrying the creative and landing page. A campaign on its own
    is accepted by the API and never serves.
    """

    def __init__(self, client: ProfileClient) -> None:
        self.campaigns: SpResource[SbCampaign] = SpResource(client, CAMPAIGNS)
        self.ad_groups: SpResource[SbAdGroup] = SpResource(client, AD_GROUPS)
        self.ads: SbAdsResource = SbAdsResource(client, ADS)
        self.keywords: SbV3Resource = SbV3Resource(client, KEYWORDS)
        self.negative_keywords: SbV3Resource = SbV3Resource(client, NEGATIVE_KEYWORDS)
        self.targets: SbTargetsResource = SbTargetsResource(client, TARGETS)


def resource_for(client: ProfileClient, kind: str) -> SpResource[Any] | None:
    """The Sponsored Brands resource behind a change plan's ``kind``, or ``None``."""
    if kind == CAMPAIGNS.kind:
        return SpResource(client, CAMPAIGNS)
    if kind == AD_GROUPS.kind:
        return SpResource(client, AD_GROUPS)
    if kind == ADS.kind:
        return SbAdsResource(client, ADS)
    if kind == TARGETS.kind:
        return SbTargetsResource(client, TARGETS)
    for spec in (KEYWORDS, NEGATIVE_KEYWORDS):
        if spec.kind == kind:
            return SbV3Resource(client, spec)
    return None


ALL_SPECS: tuple[EntitySpec[Any], ...] = (
    CAMPAIGNS,
    AD_GROUPS,
    ADS,
    KEYWORDS,
    NEGATIVE_KEYWORDS,
    TARGETS,
)

__all__ = [
    "AD_FORMATS",
    "ALL_SPECS",
    "DEFAULT_AD_FORMAT",
    "SbAdsResource",
    "SbTargetsResource",
    "SbV3Resource",
    "SponsoredBrands",
    "resource_for",
]
