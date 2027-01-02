"""Join the T20 listing/rotation fixture with the explicit P12-T12 original read."""

import pytest

from app.integrations.file_workspace.plain_text import MAX_INPUT_BYTES
from app.integrations.file_workspace.yandex_content import DownloadedText, FileDownloadUnavailable
from app.models.managers.file_content_manager import FileContentManager
from app.services.file_workspace.file_content import FileContentService
from tests.files import test_p23_t20_yandex_renewal as renewal

__source_only__ = True
store = renewal.store


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["unchanged", "revoked", "replaced_root", "expired", "too_large", "timeout"])
async def test_download_rechecks_after_metadata_only_refresh(store, change):
    downloads = []

    class Download:
        async def download(self, *, path, name, token):
            assert not store.lock.locked()
            assert (path, name, token) == ("disk:/work/a.txt", "a.txt", "new-access")
            downloads.append(path)
            if change == "revoked":
                store.connection.is_active = False
            if change == "replaced_root":
                store.connection.config["file_policy"]["root"] = "disk:/other"
            if change == "expired":
                store.now += 401
            if change == "too_large":
                return DownloadedText(b"a" * (MAX_INPUT_BYTES + 1))
            if change == "timeout":
                raise TimeoutError
            return DownloadedText(b"synthetic text")

    service = FileContentService(FileContentManager(enabled=True), client=Download())
    await store.read()
    assert store.requests == ["OAuth new-access"] and store.calls == ["old-refresh"]
    args = {**renewal.ARGS, "object_id": 7}
    # A valid grant on the original path cannot be borrowed by another actor or tenant.
    for extra in ({"actor_id": 17}, {"tenant_id": 18}):
        with pytest.raises(FileDownloadUnavailable):
            await service.original(**{**args, **extra})
    assert not downloads
    if change == "unchanged":
        result = await service.original(**args)
        assert result.payload == b"synthetic text" and result.filename == "original.txt"
    else:
        with pytest.raises(FileDownloadUnavailable) as err:
            await service.original(**args)
        assert str(err.value) == "file_download_unavailable"
    assert len(downloads) == 1 and store.calls == ["old-refresh"]
