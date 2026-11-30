"""Manual VK search probe for the discovery step (read-only).

    python -m scripts.vk_probe "дизайн интерьера" --city Киров
    python -m scripts.vk_probe "дизайн интерьера" --city Киров --city-id 66 --kind person

Runs the same `preview_population` the editor preview and the task run use, so what this
prints is what a task would find. It reads the platform row, the VK source owner and the
owner's stored user token; it writes nothing. Requires the repository `.env`.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select

from app.core.database import async_session_maker
from app.services.collection.population import PopulationError, preview_population


async def _vk_owner() -> tuple[int, int]:
    """The tenant and owner of the first active VK source, which carry the token."""
    from app.models import Platform, Source

    async with async_session_maker() as session:
        row = (
            await session.execute(
                select(Source.tenant_id, Source.owner_user_id)
                .join(Platform, Platform.id == Source.platform_id)
                .where(Platform.platform_type == "vk", Source.is_active.is_(True))
                .order_by(Source.id)
            )
        ).first()
    if row is None or row.owner_user_id is None:
        raise SystemExit("No active VK source with an owner; connect VK in Settings first.")
    return int(row.tenant_id), int(row.owner_user_id)


async def run(args: argparse.Namespace) -> int:
    tenant_id, owner_user_id = (args.tenant, args.owner) if args.tenant and args.owner else await _vk_owner()
    try:
        result = await preview_population(
            tenant_id=tenant_id,
            platform_key="vk",
            queries=args.phrases,
            kinds=args.kind or ["person", "community"],
            city_name=args.city or None,
            city_id=args.city_id,
            limit=args.limit,
            owner_user_id=owner_user_id,
        )
    except PopulationError as error:
        print(f"refused: {error.code} — {error.hint or ''}")
        return 2

    for city in result["cities"]:
        mark = "*" if city["id"] == result["city_id"] else " "
        region = f", {city['region']}" if city.get("region") else ""
        print(f"{mark} city {city['id']:>9} {city['title']}{region}")
    if result["city_ambiguous"]:
        print("city is ambiguous: pick one with --city-id")
    print(f"entities: {len(result['entities'])}")
    for item in result["entities"][: args.limit]:
        print(f"  {item['kind']:<9} {item['external_id']:>12}  {item['name'] or ''}  {item['href']}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phrases", nargs="+", help="one or more search phrases")
    parser.add_argument("--city", default="", help="city name to resolve")
    parser.add_argument("--city-id", type=int, default=None, help="VK city id, skips resolution")
    parser.add_argument(
        "--kind",
        action="append",
        choices=("person", "community"),
        help="what to search; repeatable, defaults to both",
    )
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--tenant", type=int, help="tenant id override")
    parser.add_argument("--owner", type=int, help="VK account owner id override")
    return asyncio.run(run(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
