"""T105: a generation is private storage metadata, not an OAuth grant or an ORM field."""

import pytest
from sqlalchemy import Uuid, select

from app.models import UserCredential
from app.services.social.vk_access import VKSelectionError, parse_vk_selection

__source_only__ = True


def test_generation_is_in_ddl_but_not_in_ordinary_vault_reads_or_writes():
    generation = UserCredential.__table__.c.vk_search_generation
    assert isinstance(generation.type, Uuid)
    assert generation.nullable and generation.default is None and generation.server_default is None
    assert generation.key not in UserCredential.__mapper__.attrs
    assert generation.key not in select(UserCredential).selected_columns
    assert generation.name not in str(select(UserCredential))
    with pytest.raises(TypeError):
        UserCredential(vk_search_generation=None)


def test_a_generation_is_not_a_vk_selection():
    selected = {"mode": "user", "credential_id": 5}
    assert parse_vk_selection(selected).to_dict() == selected
    with pytest.raises(VKSelectionError, match="vk_access_selection_invalid"):
        parse_vk_selection({**selected, "vk_search_generation": "e9ceca67-2232-4ca6-bd70-21e0881829ae"})
