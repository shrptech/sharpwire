"""GraphQL: `zone`/`zone_list` and `vnet`/`vnet_list`.

EVPN-era shape, reworked with the Proxmox targets; not read in v1.
"""

import strawberry
import strawberry_django

from .types import VNetType, ZoneType


@strawberry.type(name="Query")
class SharpwireQuery:
    zone: ZoneType = strawberry_django.field()
    zone_list: list[ZoneType] = strawberry_django.field()

    vnet: VNetType = strawberry_django.field()
    vnet_list: list[VNetType] = strawberry_django.field()


schema = [SharpwireQuery]
