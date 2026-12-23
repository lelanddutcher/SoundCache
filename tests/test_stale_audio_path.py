"""A sound whose audio was renamed after packaging must still index to the real file."""
from sound_vault.vault.indexer import _audio_from_data


def _find(folder, name):
    data = {"paths": {"audio": f"/nas/old/{folder.name}/{name}"}}
    return _audio_from_data(folder, data, scan_folder=True, validate=False)


def test_summary_index_uses_the_file_on_disk_when_the_recorded_name_is_stale(tmp_path):
    folder = tmp_path / "sounds" / "500 - x"
    folder.mkdir(parents=True)
    (folder / "._new.m4a").write_bytes(b"shadow")
    real = folder / "new.m4a"
    real.write_bytes(b"audio")
    assert _find(folder, "old [TikTok favorite sound].m4a") == real


def test_recorded_name_is_kept_when_it_exists_or_nothing_else_does(tmp_path):
    folder = tmp_path / "sounds" / "500 - x"
    folder.mkdir(parents=True)
    assert _find(folder, "b.m4a").name == "b.m4a"  # offline vault: don't drop the path
    (folder / "a.m4a").write_bytes(b"x")
    (folder / "b.m4a").write_bytes(b"x")
    assert _find(folder, "b.m4a").name == "b.m4a"
