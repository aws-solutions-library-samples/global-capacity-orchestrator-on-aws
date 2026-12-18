"""Where a job's input data is, and what moving it to each Region would cost.

``gco capacity recommend-region --data`` and ``--dataset`` (and the same
options of ``gco jobs submit-sqs --auto-region``) name the S3 data a job reads.
This module finds each input's Region, its size and the AWS price of moving it
between two Regions, and turns them into the per-Region transfer costs that
the Region ranking in :mod:`cli.capacity.multi_region` weighs.

Every AWS read goes through a client the caller can replace, and a read that
fails leaves that one fact unknown, with a note saying why: an input whose
Region is unknown is not weighed, an input of unknown size still counts for
locality, and without prices the Regions are compared on the GB they move.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

#: How much the data term weighs against the capacity score, on the weighted
#: ranking's 0-1 scale (its six signal weights sum to 1): as much as the Spot
#: placement score, the heaviest capacity signal.
DEFAULT_DATA_WEIGHT = 0.25
#: ``ListObjectsV2`` pages (up to 1,000 objects each) read to size a prefix; a
#: longer listing stops there and its size is reported as a lower bound.
MAX_LISTING_PAGES = 10
#: GB as the rest of the CLI counts it.
BYTES_PER_GB = 1024**3
#: The Region of the AWS Price List endpoint, as the capacity checker uses it.
PRICE_LIST_REGION = "us-east-1"
#: Standard inter-Region transfer in the Price List: data out of the
#: ``fromRegionCode`` Region into the ``toRegionCode`` one. Other products with
#: the same Regions and transfer type (Multipath Resilience) have other usage
#: types, so the usage type picks the standard one.
_TRANSFER_TYPE = "InterRegion Outbound"
_STANDARD_USAGE_SUFFIX = "-AWS-Out-Bytes"
#: 3 to 63 lowercase letters, digits, dots and hyphens, starting and ending
#: with a letter or a digit.
_BUCKET_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_NOT_FOUND = frozenset({"404", "NoSuchBucket", "NotFound"})

#: What a ranking compares the Regions' costs on, from the best basis down:
#: the estimated USD when every size and price is known, the GB to move when a
#: price is not, the number of inputs to move when a size is not.
BASIS_USD = "usd"
BASIS_GB = "gb"
BASIS_INPUTS = "inputs"
BASIS_LABELS = {
    BASIS_USD: "estimated transfer cost",
    BASIS_GB: "GB to move (transfer prices unknown)",
    BASIS_INPUTS: "inputs to move (an input's size is unknown)",
}

#: Inter-Region prices per (from, to) Region pair for the process: a price, or
#: ``None`` when the Price List answered without one. Refusals are not kept.
_PRICES: dict[tuple[str, str], float | None] = {}
_PRICES_LOCK = threading.Lock()

#: Looks up the inter-Region price per GB from one Region to another.
type PricePerGb = Callable[[str, str], float | None]


@dataclass(frozen=True)
class DataInput:
    """One input of a job: the Regions that hold a copy, and its size.

    ``uri`` is ``s3://bucket[/prefix]``, or ``dataset:<name>`` for a
    ``gco datasets`` dataset (``dataset`` is then its name). ``locations``
    holds every Region with a copy: one for a plain bucket, one per complete
    copy of a dataset, none when no Region could be found, and then the input
    is not weighed. ``size_gb`` is ``None`` when the size could not be read;
    ``size_is_lower_bound`` says the listing stopped before the end. ``notes``
    says what could not be read, and why.
    """

    uri: str
    locations: tuple[str, ...] = ()
    size_gb: float | None = None
    size_is_lower_bound: bool = False
    notes: tuple[str, ...] = ()
    dataset: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """The input as the recommendation's ``data_locality.inputs`` reports it."""
        return {
            "uri": self.uri,
            "dataset": self.dataset,
            "locations": list(self.locations),
            "size_gb": None if self.size_gb is None else round(self.size_gb, 3),
            "size_is_lower_bound": self.size_is_lower_bound,
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class RegionTransfer:
    """What running a job in ``region`` would move of its inputs.

    An input moves when it has a known copy and none of them is in the
    Region. ``estimated_usd`` takes each input from its cheapest copy and is
    ``None`` when a size or a price it needs is unknown; ``all_local`` says
    every input is known to have a copy in the Region.
    """

    region: str
    gb_to_move: float = 0.0
    gb_is_lower_bound: bool = False
    estimated_usd: float | None = 0.0
    inputs_to_move: int = 0
    unsized_inputs_to_move: int = 0
    all_local: bool = False


def transfer_costs(
    inputs: Sequence[DataInput],
    regions: Iterable[str],
    *,
    price_per_gb: PricePerGb | None = None,
) -> dict[str, RegionTransfer]:
    """Per Region of ``regions``, the inputs it would have to pull and what that costs.

    ``price_per_gb(from_region, to_region)`` is the inter-Region price, or
    ``None`` where it is unknown; without it, no cost that needs a price is known.
    """
    return {region: _region_transfer(inputs, region, price_per_gb) for region in regions}


def _region_transfer(
    inputs: Sequence[DataInput], region: str, price_per_gb: PricePerGb | None
) -> RegionTransfer:
    gb = 0.0
    usd: float | None = 0.0
    moving = unsized = 0
    lower_bound = False
    for item in inputs:
        if not item.locations or region in item.locations:
            continue
        moving += 1
        if item.size_gb is None:
            unsized += 1
            usd = None
            continue
        gb += item.size_gb
        lower_bound = lower_bound or item.size_is_lower_bound
        if usd is not None:
            usd = _plus_cheapest_copy(usd, item.size_gb, item.locations, region, price_per_gb)
    local = bool(inputs) and all(region in item.locations for item in inputs)
    return RegionTransfer(region, gb, lower_bound, usd, moving, unsized, local)


def _plus_cheapest_copy(
    usd: float,
    size_gb: float,
    sources: tuple[str, ...],
    region: str,
    price_per_gb: PricePerGb | None,
) -> float | None:
    """``usd`` plus moving ``size_gb`` into ``region`` from the cheapest source, or ``None``."""
    if price_per_gb is None:
        return None
    prices = [price_per_gb(source, region) for source in sources]
    known = [price for price in prices if price is not None]
    if len(known) < len(prices):
        return None
    return usd + size_gb * min(known)


def standard_transfer_price(
    price_list: Iterable[Any], source: str, destination: str
) -> float | None:
    """The USD per GB of standard transfer from ``source`` to ``destination``, or ``None``.

    ``price_list`` is a ``GetProducts`` answer's ``PriceList``: one JSON
    document per product. A product that does not parse is skipped.
    """
    for raw in price_list:
        try:
            product = json.loads(raw) if isinstance(raw, str) else raw
            attributes = product["product"]["attributes"]
            matches = (
                attributes.get("fromRegionCode") == source
                and attributes.get("toRegionCode") == destination
                and attributes.get("transferType") == _TRANSFER_TYPE
                and str(attributes.get("usagetype", "")).endswith(_STANDARD_USAGE_SUFFIX)
            )
        except AttributeError, KeyError, TypeError, ValueError:
            continue
        price = first_tier_usd(product) if matches else None
        if price is not None:
            return price
    return None


def first_tier_usd(product: Mapping[str, Any]) -> float | None:
    """The On-Demand USD price of the product's first tier (the one starting lowest)."""
    tiers: list[tuple[float, float]] = []
    try:
        for term in product["terms"]["OnDemand"].values():
            for dimension in term["priceDimensions"].values():
                begin = float(dimension.get("beginRange", 0))
                tiers.append((begin, float(dimension["pricePerUnit"]["USD"])))
    except AttributeError, KeyError, TypeError, ValueError:
        return None
    return min(tiers)[1] if tiers else None


def _pricing_client() -> Any:
    return boto3.client("pricing", region_name=PRICE_LIST_REGION)


class TransferPriceList:
    """Inter-Region transfer prices per GB, from the AWS Price List API.

    One ``GetProducts`` call per Region pair, cached for the process. After a
    refusal (no ``pricing:GetProducts`` permission, or no Price List endpoint
    for the partition's credentials) it asks no more, and every price it has
    not cached is unknown. ``notes`` says so, and names each pair the Price
    List has no price for.
    """

    def __init__(self, client_factory: Callable[[], Any] | None = None) -> None:
        self._client_factory = client_factory or _pricing_client
        self._client: Any = None
        self._refused = False
        self.notes: list[str] = []

    def per_gb(self, source: str, destination: str) -> float | None:
        """USD per GB moved from ``source`` to ``destination``; 0 within one Region."""
        if source == destination:
            return 0.0
        key = (source, destination)
        with _PRICES_LOCK:
            cached = key in _PRICES
            price = _PRICES.get(key)
        if not cached:
            if self._refused:
                return None
            try:
                price = self._lookup(source, destination)
            except Exception as exc:  # prices are optional: the ranking goes on without them
                self._refused = True
                self.notes.append(
                    f"Transfer prices are unknown: the AWS Price List could not be read ({exc})"
                )
                return None
            with _PRICES_LOCK:
                _PRICES[key] = price
        if price is None:
            self.notes.append(
                f"The AWS Price List has no inter-Region transfer price from {source} to "
                f"{destination}"
            )
        return price

    def _lookup(self, source: str, destination: str) -> float | None:
        if self._client is None:
            self._client = self._client_factory()
        response = self._client.get_products(
            ServiceCode="AWSDataTransfer",
            Filters=[
                {"Type": "TERM_MATCH", "Field": "fromRegionCode", "Value": source},
                {"Type": "TERM_MATCH", "Field": "toRegionCode", "Value": destination},
                {"Type": "TERM_MATCH", "Field": "transferType", "Value": _TRANSFER_TYPE},
            ],
            MaxResults=100,
        )
        return standard_transfer_price(response.get("PriceList") or [], source, destination)


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """``s3://bucket[/prefix]`` as the bucket and the prefix, as written.

    Raises ``ValueError`` saying how to write the URI.
    """
    if not uri.startswith("s3://"):
        raise ValueError(f"{uri!r} is not an S3 URI: write it as s3://BUCKET or s3://BUCKET/PREFIX")
    bucket, _, prefix = uri.removeprefix("s3://").partition("/")
    if _BUCKET_NAME.fullmatch(bucket) is None:
        raise ValueError(
            f"{uri!r} does not name an S3 bucket: a bucket name is 3 to 63 lowercase letters, "
            "digits, '.' or '-', starting and ending with a letter or a digit"
        )
    return bucket, prefix


def _region_header(response: Mapping[str, Any]) -> str | None:
    headers = response.get("ResponseMetadata", {}).get("HTTPHeaders", {})
    region = headers.get("x-amz-bucket-region") or response.get("BucketRegion")
    return str(region) if region else None


def bucket_region(client: Any, bucket: str) -> tuple[str | None, str | None]:
    """The Region of ``bucket`` and ``None``, or ``None`` and why it is unknown.

    ``HeadBucket`` answers with the ``x-amz-bucket-region`` header on success
    and also when it refuses (403) or redirects (301), so no permission on the
    bucket is needed. A bucket that does not exist has no Region.
    """
    try:
        response = client.head_bucket(Bucket=bucket)
    except ClientError as exc:
        region = _region_header(exc.response)
        if region:
            return region, None
        if str(exc.response.get("Error", {}).get("Code", "")) in _NOT_FOUND:
            return None, f"bucket {bucket} does not exist"
        return None, f"S3 did not say where bucket {bucket} is ({exc})"
    except Exception as exc:  # no credentials, no endpoint: the input is not weighed
        return None, f"S3 could not be asked where bucket {bucket} is ({exc})"
    region = _region_header(response)
    if region:
        return region, None
    return None, f"S3 did not say where bucket {bucket} is"


@dataclass(frozen=True)
class PrefixSize:
    """The objects under a prefix: their size in GB, how many, and whether the listing stopped."""

    size_gb: float | None
    objects: int = 0
    lower_bound: bool = False
    note: str | None = None


def prefix_size(
    client: Any, bucket: str, prefix: str, *, max_pages: int = MAX_LISTING_PAGES
) -> PrefixSize:
    """The size of the objects under ``prefix``, read as a folder.

    ``s3://bucket/train`` counts the objects under ``train/``, or the object
    ``train`` itself when that folder is empty. At most ``max_pages`` pages are
    read, and a listing that goes on is a lower bound. A listing that fails
    (no ``s3:ListBucket`` permission) leaves the size unknown.
    """
    folder = prefix if not prefix or prefix.endswith("/") else prefix + "/"
    try:
        total, count, truncated = _listed_bytes(client, bucket, folder, max_pages)
        if count == 0 and folder != prefix:
            total, count = _object_bytes(client, bucket, prefix)
    except Exception as exc:  # a size is optional: the input still counts for locality
        return PrefixSize(None, note=f"size unknown, the objects could not be listed ({exc})")
    size = PrefixSize(total / BYTES_PER_GB, count, truncated)
    if truncated:
        return replace(
            size, note=f"size is a lower bound: the listing stopped after {count:,} objects"
        )
    if count == 0:
        return replace(size, note="no objects found")
    return size


def _listed_bytes(client: Any, bucket: str, prefix: str, max_pages: int) -> tuple[int, int, bool]:
    """Total bytes and objects under ``prefix`` in up to ``max_pages`` pages, and whether it went on."""
    total = count = 0
    pages = client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
    for number, page in enumerate(pages, start=1):
        for item in page.get("Contents", []):
            total += int(item.get("Size", 0))
            count += 1
        if number >= max_pages and page.get("IsTruncated"):
            return total, count, True
    return total, count, False


def _object_bytes(client: Any, bucket: str, key: str) -> tuple[int, int]:
    """The size of the one object named ``key`` and 1, or ``(0, 0)`` when there is none."""
    contents = client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1).get("Contents", [])
    if contents and contents[0].get("Key") == key:
        return int(contents[0].get("Size", 0)), 1
    return 0, 0


def _s3_client(region: str) -> Any:
    return boto3.client("s3", region_name=region)


def resolve_s3_input(
    uri: str,
    *,
    probe_region: str,
    client_factory: Callable[[str], Any],
    size_gb: float | None = None,
    max_pages: int = MAX_LISTING_PAGES,
) -> DataInput:
    """An S3 input: its bucket's Region and, unless ``size_gb`` is given, its listed size.

    ``HeadBucket`` is asked from a client in ``probe_region``; the listing
    from one in the bucket's own Region.
    """
    bucket, prefix = parse_s3_uri(uri)
    region, why = bucket_region(client_factory(probe_region), bucket)
    if region is None:
        return DataInput(
            uri, size_gb=size_gb, notes=(f"{uri}: Region unknown, {why}; not weighed",)
        )
    if size_gb is not None:
        return DataInput(uri, (region,), size_gb)
    size = prefix_size(client_factory(region), bucket, prefix, max_pages=max_pages)
    notes = (f"{uri}: {size.note}",) if size.note else ()
    return DataInput(uri, (region,), size.size_gb, size.lower_bound, notes)


def _s3_input(
    uri: str,
    probe_region: str,
    client_factory: Callable[[str], Any],
    size_gb: float | None,
) -> DataInput:
    """:func:`resolve_s3_input`, with any failure past the URI check reported as a note.

    A malformed URI still raises ``ValueError``; a client that cannot be built
    leaves the input unlocated, so it is not weighed and the ranking goes on.
    """
    parse_s3_uri(uri)
    try:
        return resolve_s3_input(
            uri, probe_region=probe_region, client_factory=client_factory, size_gb=size_gb
        )
    except Exception as exc:  # the data step never fails the recommendation
        note = f"{uri}: S3 could not be asked ({exc}); not weighed"
        return DataInput(uri, size_gb=size_gb, notes=(note,))


def resolve_dataset_input(
    name: str,
    *,
    locate: Callable[[str], Mapping[str, str]],
    read_bytes: Callable[[str, str], int | None],
    size_gb: float | None = None,
) -> DataInput:
    """A ``gco datasets`` dataset: a location per complete copy, the size from a manifest.

    ``locate(name)`` maps each Region with a complete copy to the copy's URI
    (:func:`cli.datasets.dataset_locations`); ``read_bytes(region, uri)`` is
    the ``total_bytes`` of that copy's manifest, or ``None``.
    """
    uri = f"dataset:{name}"
    try:
        copies = dict(locate(name))
    except Exception as exc:  # the dataset is not weighed, the ranking goes on
        note = f"{uri}: its copies could not be looked up ({exc}); not weighed"
        return DataInput(uri, size_gb=size_gb, notes=(note,), dataset=name)
    if not copies:
        note = f"{uri}: no Region has a complete copy; not weighed"
        return DataInput(uri, size_gb=size_gb, notes=(note,), dataset=name)
    regions = tuple(sorted(copies))
    if size_gb is not None:
        return DataInput(uri, regions, size_gb, dataset=name)
    for region in regions:
        size = read_bytes(region, copies[region])
        if size is not None:
            return DataInput(uri, regions, size / BYTES_PER_GB, dataset=name)
    note = f"{uri}: size unknown, no copy's manifest could be read"
    return DataInput(uri, regions, notes=(note,), dataset=name)


def _dataset_locations(name: str, config: Any) -> dict[str, str]:
    from cli.datasets import dataset_locations

    return dataset_locations(name, config=config)


def _manifest_bytes(region: str, uri: str) -> int | None:
    """``total_bytes`` from the manifest of the dataset copy at ``uri``, or ``None``."""
    from cli.datasets import MANIFEST_NAME, create_s3_client, read_manifest
    from cli.datasets import parse_s3_uri as parse_copy_uri

    bucket, prefix = parse_copy_uri(uri)
    try:
        manifest = read_manifest(create_s3_client(region), bucket, prefix + MANIFEST_NAME)
    except Exception as exc:  # the size stays unknown
        logger.info("Could not read the manifest of %s: %s", uri, exc)
        return None
    value = (manifest or {}).get("total_bytes")
    return value if type(value) is int else None


def resolve_data_inputs(
    uris: Sequence[str] = (),
    datasets: Sequence[str] = (),
    *,
    probe_region: str,
    total_size_gb: float | None = None,
    config: Any = None,
    s3_client_factory: Callable[[str], Any] | None = None,
    locate_dataset: Callable[[str], Mapping[str, str]] | None = None,
    dataset_bytes: Callable[[str, str], int | None] | None = None,
) -> list[DataInput]:
    """Each ``--data`` URI and ``--dataset`` name as a :class:`DataInput`.

    ``total_size_gb`` (``--data-size-gb``) is the size of all the inputs
    together: it replaces the listings and the manifest reads, split evenly
    when there are several inputs. ``config`` is the CLI configuration the
    dataset lookups use; the other arguments replace the AWS reads in tests.
    """
    count = len(uris) + len(datasets)
    share = total_size_gb / count if total_size_gb is not None and count else None
    factory = s3_client_factory or _s3_client
    clients: dict[str, Any] = {}

    def client(region: str) -> Any:
        if region not in clients:
            clients[region] = factory(region)
        return clients[region]

    def locate(name: str) -> Mapping[str, str]:
        return locate_dataset(name) if locate_dataset else _dataset_locations(name, config)

    read_bytes = dataset_bytes or _manifest_bytes
    inputs = [_s3_input(uri, probe_region, client, share) for uri in uris]
    inputs += [
        resolve_dataset_input(name, locate=locate, read_bytes=read_bytes, size_gb=share)
        for name in datasets
    ]
    if total_size_gb is not None and count > 1:
        note = (
            f"counted as {format_gb(total_size_gb / count)} of the {format_gb(total_size_gb)} given"
        )
        inputs = [replace(item, notes=(*item.notes, f"{item.uri}: {note}")) for item in inputs]
    return inputs


def format_gb(gb: float) -> str:
    """``0.0 GB``, ``under 0.1 GB``, ``0.4 GB``, ``12.5 GB``, ``120 GB`` or ``1,234 GB``."""
    if 0 < gb < 0.05:
        return "under 0.1 GB"
    return f"{gb:,.1f} GB" if gb < 100 else f"{gb:,.0f} GB"


def format_usd(usd: float) -> str:
    """``$2.40``, ``$0.00``, or ``under $0.01`` for a cost below half a cent."""
    return "under $0.01" if 0 < usd < 0.005 else f"${usd:,.2f}"


def format_amount(gb: float, *, lower_bound: bool = False, unsized: int = 0) -> str:
    """What a Region moves: ``120 GB``, ``at least 120 GB``, ``1 input of unknown size``."""
    parts = []
    if gb > 0 or not unsized:
        parts.append(("at least " if lower_bound else "") + format_gb(gb))
    if unsized:
        parts.append(f"{unsized} input{'s' if unsized > 1 else ''} of unknown size")
    return " and ".join(parts)


def _moved(row: RegionTransfer, noun: str = "") -> str:
    """``120 GB<noun> for about $2.40``, without the cost when it is unknown."""
    amount = format_amount(
        row.gb_to_move, lower_bound=row.gb_is_lower_bound, unsized=row.unsized_inputs_to_move
    )
    if row.estimated_usd is None:
        return f"{amount}{noun}"
    return f"{amount}{noun} for about {format_usd(row.estimated_usd)}"


def _cost(row: RegionTransfer, basis: str | None) -> float:
    if basis == BASIS_USD:
        return row.estimated_usd or 0.0
    if basis == BASIS_GB:
        return row.gb_to_move
    if basis == BASIS_INPUTS:
        return float(row.inputs_to_move)
    return 0.0


@dataclass(frozen=True)
class DataPlacement:
    """A job's inputs and what each candidate Region would move of them, for one ranking.

    ``weight`` is how much the data term counts against capacity
    (:data:`DEFAULT_DATA_WEIGHT`); ``price_notes`` says what the Price List
    could not tell.
    """

    inputs: tuple[DataInput, ...]
    weight: float
    transfers: Mapping[str, RegionTransfer]
    price_notes: tuple[str, ...] = ()

    @property
    def located(self) -> bool:
        """Whether any input's Region is known, so the data can be weighed at all."""
        return any(item.locations for item in self.inputs)

    def notes(self) -> list[str]:
        """What could not be read about the inputs and the prices, each note once."""
        notes = [note for item in self.inputs for note in item.notes]
        if not self.located:
            notes.append("No input's Region is known, so the data is not weighed")
        return list(dict.fromkeys([*notes, *self.price_notes]))

    def basis(self, regions: Sequence[str]) -> str | None:
        """What ``regions`` are compared on (``usd``, ``gb``, ``inputs``), or ``None``."""
        rows = [self.transfers[region] for region in regions]
        if not rows or not self.located:
            return None
        if all(row.estimated_usd is not None for row in rows):
            return BASIS_USD
        if not any(row.unsized_inputs_to_move for row in rows):
            return BASIS_GB
        return BASIS_INPUTS

    def relative_costs(self, regions: Sequence[str]) -> dict[str, float]:
        """Each Region's cost relative to the costliest of ``regions``: 0 to 1.

        A Region that holds every input is 0 and the costliest is 1; all are 0
        when nothing is known or nothing has to move.
        """
        basis = self.basis(regions)
        costs = {region: _cost(self.transfers[region], basis) for region in regions}
        worst = max(costs.values(), default=0.0)
        if worst <= 0:
            return dict.fromkeys(regions, 0.0)
        return {region: cost / worst for region, cost in costs.items()}

    def region_record(self, region: str, relative: float, score: float) -> dict[str, Any]:
        """A ranking entry's ``data_locality``: what the Region moves and the score it adds."""
        row = self.transfers[region]
        return {
            "gb_to_move": round(row.gb_to_move, 3),
            "gb_is_lower_bound": row.gb_is_lower_bound,
            "estimated_usd": None if row.estimated_usd is None else round(row.estimated_usd, 4),
            "inputs_to_move": row.inputs_to_move,
            "inputs_of_unknown_size": row.unsized_inputs_to_move,
            "all_local": row.all_local,
            "relative_cost": round(relative, 4),
            "score": score,
        }

    def summary(
        self, regions: Sequence[str], *, capacity_pick: str | None, weighed: bool
    ) -> dict[str, Any]:
        """The recommendation's ``data_locality``: the inputs, the basis and the notes."""
        return {
            "weighed": weighed,
            "weight": self.weight,
            "basis": self.basis(regions),
            "capacity_pick": capacity_pick,
            "inputs": [item.to_dict() for item in self.inputs],
            "notes": self.notes(),
        }

    def reason(self, best: str, capacity_pick: str) -> str:
        """The reason phrase for picking ``best`` over ``capacity_pick``, the capacity choice."""
        if not self.located:
            return "input data location unknown, not weighed"
        row = self.transfers[best]
        if row.inputs_to_move:
            phrase = f"{best} would move {_moved(row, ' of input')}"
        else:
            phrase = f"{self._local_amount(best)} in {best}"
        if best == capacity_pick:
            return phrase
        return f"{phrase}; {capacity_pick} would move {_moved(self.transfers[capacity_pick])}"

    def _local_amount(self, region: str) -> str:
        local = [item for item in self.inputs if region in item.locations]
        if any(item.size_gb is None for item in local):
            return "the input is"
        total = sum(item.size_gb or 0.0 for item in local)
        bound = "at least " if any(item.size_is_lower_bound for item in local) else ""
        return f"{bound}{format_gb(total)} of input is"


def plan_data_placement(
    inputs: Sequence[DataInput],
    regions: Iterable[str],
    *,
    weight: float = DEFAULT_DATA_WEIGHT,
    prices: TransferPriceList | None = None,
) -> DataPlacement:
    """What each of ``regions`` would move of ``inputs``, priced once for one ranking.

    Raises ``ValueError`` for a negative ``weight``.
    """
    if weight < 0:
        raise ValueError(f"The data weight must be 0 or more, not {weight}")
    price_per_gb = prices.per_gb if prices is not None else None
    transfers = transfer_costs(inputs, regions, price_per_gb=price_per_gb)
    notes = tuple(prices.notes) if prices is not None else ()
    return DataPlacement(tuple(inputs), weight, transfers, notes)
