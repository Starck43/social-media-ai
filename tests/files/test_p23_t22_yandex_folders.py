"""Validate every picker selection before reading or persisting any root."""

import pytest

from app.services.file_workspace.connections import (
    FolderConnectionInputError,
    create_yandex_connections,
    validate_yandex_folders,
)


@pytest.mark.parametrize(
    "folders",
    [
        [],
        [(f"/folder{i}", "read") for i in range(11)],
        [("/", "list")],
        [("disk:/", "read")],
        [("/one", "write")],
        [("/one", "list"), ("disk:/one", "read")],
        [("/one/two", "list"), ("/one", "read")],
        [("/one", "read"), ("/one/two", "list")],
        [("/one", "read"), ("/one/../two", "list")],
        [("/one", "read"), ("/two%2Fthree", "list")],
        [("/" + "a" * 1024, "read")],
        [("/" + "д" * 1023, "read")],
        [(None, "read")],
        [("/one",)],
    ],
)
def test_invalid_or_overlapping_folders(folders):
    with pytest.raises(FolderConnectionInputError) as exc:
        validate_yandex_folders(folders)
    assert "/one" not in str(exc.value)


def test_distinct_folder_components_and_limit():
    folders = [("disk:/one", "read"), ("/one-more", "list")] + [(f"/other/{i}", "read") for i in range(8)]
    assert validate_yandex_folders(folders) == [("/one", "read"), *folders[1:]]


async def test_grant_must_match_the_verified_access_token():
    with pytest.raises(FolderConnectionInputError, match="invalid_token"):
        await create_yandex_connections(
            tenant_id=1,
            actor_id=2,
            folders=[("/one", "list"), ("/two", "read")],
            oauth_token="verified",
            disk_grant="different",
        )
