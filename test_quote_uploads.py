from pathlib import Path

from services.quote_uploads import quote_photo_storage_filename


def test_quote_photo_filename_discards_client_path_components():
    filename = quote_photo_storage_filename(r"..\..\private\photo.jpg")

    assert Path(filename).name == filename
    assert "/" not in filename
    assert "\\" not in filename
    assert filename.endswith("_photo.jpg")


def test_quote_photo_filename_is_unique_for_repeated_original_names():
    first = quote_photo_storage_filename("photo.jpg")
    second = quote_photo_storage_filename("photo.jpg")

    assert first != second
